"""Regression tests for the ERP hardening, phase 1 (audit of 2026-12-27: H1, H2, H4, H6, M2-M5).

Run from backend_py/:   .venv\\Scripts\\python -m unittest tests.test_hardening_phase1 -v
M1 and the invoice half of M3 are in test_invoice_pdf.py, next to the other invoice rules.

Guarded fake database (same pattern as test_audit_fixes.py): DATABASE_URL points at a blocked
host, app.db's create_engine raises, and the engine is an in-memory SQLite database.

SQLite has one writer, so two requests can't really overlap here. `meanwhile()` reproduces what
PostgreSQL does under READ COMMITTED instead: another person's change commits while this request
waits for its advisory lock or, when it takes no lock, just before it writes.
"""

from __future__ import annotations

import logging
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path

os.environ["DATABASE_URL"] = "postgresql://blocked:blocked@blocked.invalid:1/blocked"
os.environ["JWT_SECRET"] = "t" * 48 + "-hardening-tests-only"
os.environ["DISABLE_STARTUP_TASKS"] = "true"
for _k in [k for k in os.environ if k.startswith("ZOHO_") or k.startswith("PG") or k == "POSTGRES_URL"]:
    del os.environ[_k]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.getLogger("httpx").setLevel(logging.WARNING)

from sqlalchemy import create_engine, event, text  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import app.db as db  # noqa: E402

SCHEMA = """
CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, email TEXT, password TEXT, role TEXT,
    is_active INTEGER DEFAULT 1, token_version INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE suppliers (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);
CREATE TABLE inventory (id INTEGER PRIMARY KEY AUTOINCREMENT, supplier_id INTEGER, weight NUMERIC NOT NULL,
    type TEXT NOT NULL, date TEXT NOT NULL);
CREATE TABLE batches (id INTEGER PRIMARY KEY AUTOINCREMENT, batch_number TEXT, input_tyres NUMERIC NOT NULL,
    oil_output NUMERIC, gas_output NUMERIC, carbon_output NUMERIC, steel_output NUMERIC, status TEXT NOT NULL,
    start_time TEXT, end_time TEXT, date TEXT NOT NULL);
CREATE TABLE sales (id INTEGER PRIMARY KEY AUTOINCREMENT, product_type TEXT NOT NULL, quantity NUMERIC NOT NULL,
    price_per_unit NUMERIC NOT NULL, buyer TEXT NOT NULL, date TEXT NOT NULL, booking_id INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE invoices (id INTEGER PRIMARY KEY AUTOINCREMENT, invoice_number TEXT, payment_status TEXT);
CREATE TABLE settings (setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL, updated_at TEXT);
CREATE TABLE live_rates (product_type TEXT PRIMARY KEY, unit_price NUMERIC NOT NULL, updated_at TEXT);
CREATE TABLE bookings (id INTEGER PRIMARY KEY AUTOINCREMENT, order_ref TEXT, user_id INTEGER NOT NULL,
    product_type TEXT, quantity NUMERIC, unit_price NUMERIC, taxable_amount NUMERIC, tax_amount NUMERIC,
    grand_total NUMERIC, payment_status TEXT, payment_method TEXT, payment_reference TEXT, payment_amount NUMERIC,
    payment_date TEXT, payment_verified_at TEXT, payment_verified_by INTEGER, status TEXT, delivery_address TEXT,
    notes TEXT, billing_name TEXT, billing_gstin TEXT, billing_address TEXT, billing_state TEXT,
    billing_state_code TEXT, invoice_id INTEGER, invoice_number TEXT, rejection_reason TEXT,
    stock_deducted INTEGER DEFAULT 0, shipped_at TEXT, refund_due INTEGER DEFAULT 0, refund_reference TEXT,
    refund_date TEXT, refund_note TEXT, refunded_at TEXT, refunded_by INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE booking_events (id INTEGER PRIMARY KEY AUTOINCREMENT, booking_id INTEGER NOT NULL, action TEXT NOT NULL,
    from_status TEXT, to_status TEXT, from_payment_status TEXT, to_payment_status TEXT, actor_id INTEGER, note TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP)
"""

USERS = {"Admin": 1, "Accountant": 2, "Buyer": 3, "Buyer2": 4, "Admin2": 5, "Admin3": 6}


def _fake_engine():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _functions(dbapi_conn, _record):
        dbapi_conn.create_function("hashtext", 1, lambda s: hash(s) & 0x7FFFFFFF)
        dbapi_conn.create_function("pg_advisory_xact_lock", 1, lambda _n: None)

    return engine


def _blocked(*_a, **_k):
    raise RuntimeError("tests: real database access is blocked")


db.create_engine = _blocked  # target guard
db._engine = _fake_engine()

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402
from app.security import generate_token  # noqa: E402

CLIENT = TestClient(create_app())


def role_of(who: str) -> str:
    return who.rstrip("0123456789")


TOKENS = {who: generate_token(uid, role_of(who), 0) for who, uid in USERS.items()}


def call(method: str, url: str, who: str, body=None):
    return CLIENT.request(method, url, json=body, headers={"Authorization": f"Bearer {TOKENS[who]}"})


def run_sql(sql: str, params: dict | None = None):
    with db._engine.begin() as conn:
        result = conn.execute(text(sql), params or {})
        return [dict(r) for r in result.mappings()] if result.returns_rows else None


@contextmanager
def meanwhile(*changes: str):
    """Commits `changes` as another person would while this request waits for its lock
    (or just before its first write when it takes no lock)."""
    done = []

    def before(_conn, cursor, statement, _params, _context, _many):
        first_write = statement.lstrip().upper().startswith(("UPDATE", "DELETE", "INSERT"))
        if not done and ("pg_advisory_xact_lock" in statement or first_write):
            done.append(True)
            for sql in changes:
                cursor.connection.execute(sql)

    engine = db._engine
    event.listen(engine, "before_cursor_execute", before)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", before)
    assert done, "the request neither locked nor wrote anything"


class Base(unittest.TestCase):
    def setUp(self):
        with db._engine.begin() as conn:
            for stmt in [s for s in SCHEMA.split(";") if s.strip()]:
                name = stmt.split("TABLE")[1].split("(")[0].strip()
                conn.execute(text(f"DROP TABLE IF EXISTS {name}"))
                conn.exec_driver_sql(stmt)
            for who, uid in USERS.items():
                conn.execute(text("INSERT INTO users (id, name, email, password, role) VALUES (:i, :n, :e, 'x', :r)"),
                             {"i": uid, "n": who, "e": f"{who.lower()}@test.invalid", "r": role_of(who)})
            conn.execute(text("INSERT INTO live_rates (product_type, unit_price) VALUES ('Oil', 46.5)"))

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def batch(self, oil=1000, status="Completed", tyres=5000):
        run_sql("INSERT INTO batches (batch_number, input_tyres, oil_output, carbon_output, steel_output, gas_output, "
                "status, date) VALUES ('B', :t, :o, 50, 20, 5, :s, '2026-12-01')", {"t": tyres, "o": oil, "s": status})
        return run_sql("SELECT MAX(id) AS id FROM batches")[0]["id"]

    def sale(self, quantity, product="Oil", buyer="Walk-in"):
        run_sql("INSERT INTO sales (product_type, quantity, price_per_unit, buyer, date) "
                "VALUES (:p, :q, 0, :b, '2026-12-02')", {"p": product, "q": quantity, "b": buyer})
        return run_sql("SELECT MAX(id) AS id FROM sales")[0]["id"]

    def order(self, who="Buyer", reference="UTR123456", payment="Pending Verification", status="Pending Approval", **kw):
        row = {"u": USERS[who], "p": payment, "r": reference, "s": status, "due": 0, "at": None, **kw}
        run_sql("INSERT INTO bookings (order_ref, user_id, product_type, quantity, unit_price, grand_total, "
                "payment_amount, payment_status, payment_method, payment_reference, status, refund_due, refunded_at) "
                "VALUES ('x', :u, 'Oil', 10, 50, 590, 590, :p, 'UPI', :r, :s, :due, :at)", row)
        oid = run_sql("SELECT MAX(id) AS id FROM bookings")[0]["id"]
        run_sql("UPDATE bookings SET order_ref = :r WHERE id = :i", {"r": f"#BK-{oid:04d}", "i": oid})
        return oid

    def row(self, oid):
        return run_sql("SELECT * FROM bookings WHERE id = :i", {"i": oid})[0]

    def events(self, oid):
        return run_sql("SELECT action, from_payment_status, to_payment_status, actor_id, note FROM booking_events "
                       "WHERE booking_id = :i ORDER BY id", {"i": oid})


# ── H1: an order closed before its payment was checked ────────────────────────
class ClosedBeforeVerification(Base):
    def close(self, how="cancel", **kw):
        oid = self.order(**kw)
        if how == "cancel":
            self.ok(call("PATCH", f"/api/bookings/{oid}/status", "Admin", {"status": "Cancelled", "reason": "withdrawn"}))
        else:
            self.ok(call("POST", f"/api/bookings/{oid}/reject", "Admin", {"reason": "no capacity"}))
        return oid

    def test_closing_keeps_the_payment_open(self):
        for how in ("cancel", "reject"):
            with self.subTest(how=how):
                row = self.row(self.close(how))
                self.assertEqual((row["refund_due"], row["payment_status"]), (1, "Pending Verification"))

    def test_nothing_is_due_without_a_payment(self):
        for payment in ("Pending", "Failed"):
            with self.subTest(payment=payment):
                self.assertEqual(self.row(self.close(payment=payment))["refund_due"], 0)

    def test_refund_records_that_the_money_had_arrived(self):
        oid = self.close()
        self.ok(call("POST", f"/api/bookings/{oid}/refund", "Admin", {"refund_reference": "REFUND001"}))
        row = self.row(oid)
        self.assertEqual((row["refund_due"], row["refund_reference"], row["payment_status"], row["payment_verified_by"]),
                         (0, "REFUND001", "Paid", USERS["Admin"]))
        last = self.events(oid)[-1]
        self.assertEqual((last["action"], last["from_payment_status"], last["to_payment_status"]),
                         ("refund", "Pending Verification", "Paid"))

    def test_money_never_received(self):
        oid = self.close()
        url = f"/api/bookings/{oid}/payment-not-received"
        self.assertEqual(call("POST", url, "Accountant", {"reason": "not in statement"}).status_code, 403)
        self.assertEqual(call("POST", url, "Buyer", {"reason": "not in statement"}).status_code, 403)
        self.assertEqual(call("POST", url, "Admin", {}).status_code, 400)           # says why
        self.ok(call("POST", url, "Admin", {"reason": "not in statement"}))
        row = self.row(oid)
        self.assertEqual((row["refund_due"], row["payment_status"], row["status"], row["rejection_reason"]),
                         (0, "Failed", "Cancelled", "withdrawn"))
        last = self.events(oid)[-1]
        self.assertEqual((last["action"], last["actor_id"], last["note"]),
                         ("payment_not_received", USERS["Admin"], "not in statement"))
        self.assertEqual(call("POST", url, "Admin", {"reason": "again"}).status_code, 409)
        self.assertEqual(call("POST", f"/api/bookings/{oid}/refund", "Admin",
                              {"refund_reference": "REFUND001"}).status_code, 409)

    def test_not_received_only_for_closed_unchecked_orders(self):
        for kw in ({}, {"payment": "Paid", "status": "Cancelled", "due": 1}, {"payment": "Paid", "status": "Accepted"}):
            with self.subTest(kw=kw):
                oid = self.order(**kw)
                before = self.row(oid)
                r = call("POST", f"/api/bookings/{oid}/payment-not-received", "Admin", {"reason": "x"})
                self.assertEqual(r.status_code, 409)
                self.assertEqual(self.row(oid), before)

    def test_orders_stuck_before_the_fix_can_be_settled(self):
        """Closed earlier with refund_due = 0: both ways out work without changing the data first."""
        a = self.order(status="Cancelled", reference="OLDUTR0001")
        b = self.order(status="Rejected", reference="OLDUTR0002")
        self.ok(call("POST", f"/api/bookings/{a}/refund", "Admin", {"refund_reference": "REFUND001"}))
        self.ok(call("POST", f"/api/bookings/{b}/payment-not-received", "Admin", {"reason": "not in statement"}))

    def test_refund_and_not_received_at_the_same_time(self):
        oid = self.close()
        with meanwhile(f"UPDATE bookings SET refund_due = 0, payment_status = 'Failed' WHERE id = {oid}"):
            r = call("POST", f"/api/bookings/{oid}/refund", "Admin", {"refund_reference": "REFUND001"})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIsNone(self.row(oid)["refunded_at"])


# ── H2: one bank reference on several orders ──────────────────────────────────
class ReusedReference(Base):
    def verify(self, oid, body=None):
        return call("POST", f"/api/bookings/{oid}/verify-payment", "Accountant", body)

    def test_reuse_is_stopped_and_explained(self):
        first = self.order(reference="utr-AB1234", payment="Paid")
        second = self.order("Buyer2", reference="UTR-ab1234")                       # letter case is no way round it
        r = self.verify(second)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertTrue(r.json()["duplicate_reference"])
        self.assertEqual([o["id"] for o in r.json()["orders"]], [first])
        self.assertIn(f"#BK-{first:04d}", r.json()["message"])
        self.assertEqual(self.row(second)["payment_status"], "Pending Verification")
        self.assertEqual(self.events(second), [])

    def test_waiting_orders_count_too(self):
        first, _ = self.order(), self.order("Buyer2")
        self.assertEqual(self.verify(first).status_code, 409)

    def test_a_rejected_payment_frees_the_reference(self):
        self.order(payment="Failed", status="Pending Payment")
        self.ok(self.verify(self.order()))

    def test_one_transfer_for_several_orders_needs_a_note(self):
        first, second = self.order(payment="Paid"), self.order()
        self.assertEqual(self.verify(second, {"confirm_duplicate": True}).status_code, 400)
        self.assertEqual(self.verify(second, {"confirm_duplicate": "yes", "note": "n"}).status_code, 409)
        self.ok(self.verify(second, {"confirm_duplicate": True, "note": "One transfer for both orders"}))
        self.assertEqual(self.row(second)["payment_status"], "Paid")
        note = self.events(second)[-1]["note"]
        self.assertIn(f"#BK-{first:04d}", note)
        self.assertIn("One transfer for both orders", note)

    def test_two_verifications_at_once(self):
        first = self.order(payment="Failed", status="Pending Payment")
        second = self.order("Buyer2")
        with meanwhile(f"UPDATE bookings SET payment_status = 'Paid' WHERE id = {first}"):
            r = self.verify(second)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.row(second)["payment_status"], "Pending Verification")

    def test_payment_resubmitted_while_it_is_being_verified(self):
        """Same statuses as before, but another reference: not the one that was checked in the bank."""
        oid = self.order()
        with meanwhile(f"UPDATE bookings SET payment_reference = 'OTHER00001' WHERE id = {oid}"):
            r = self.verify(oid)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.row(oid)["payment_status"], "Pending Verification")

    def test_buyer_is_not_told(self):
        self.order(payment="Paid")
        oid = self.order("Buyer2", reference=None, payment="Pending", status="Pending Payment")
        r = call("POST", f"/api/bookings/{oid}/payment", "Buyer2", {"payment_reference": "UTR123456"})
        self.assertNotIn("duplicate", self.ok(r)["message"].lower())

    def test_refund_of_an_unchecked_payment_is_covered(self):
        self.order(payment="Paid")
        oid = self.order("Buyer2", status="Cancelled", due=1)
        url, body = f"/api/bookings/{oid}/refund", {"refund_reference": "REFUND001"}
        r = call("POST", url, "Admin", body)
        self.assertEqual((r.status_code, r.json().get("duplicate_reference")), (409, True), r.text)
        self.assertEqual(self.row(oid)["refund_due"], 1)
        self.ok(call("POST", url, "Admin", {**body, "confirm_duplicate": True, "note": "Bank shows two credits"}))

    def test_refund_of_a_checked_payment_is_not_asked_again(self):
        self.order(payment="Paid")
        oid = self.order("Buyer2", payment="Paid", status="Cancelled", due=1)
        self.ok(call("POST", f"/api/bookings/{oid}/refund", "Admin", {"refund_reference": "REFUND001"}))


# ── H4: a stale edit must not undo someone else's change ──────────────────────
class LostUpdates(Base):
    def test_batch_is_not_reopened(self):
        bid = self.batch(status="In-Progress")
        with meanwhile(f"UPDATE batches SET status = 'Completed', oil_output = 1200 WHERE id = {bid}"):
            r = call("PUT", f"/api/batches/{bid}", "Admin", {"status": "In-Progress", "oil_output": 40})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(run_sql("SELECT status, oil_output FROM batches"), [{"status": "Completed", "oil_output": 1200}])

    def test_editing_a_buyer_name_keeps_the_new_quantity(self):
        self.batch(1000)
        sid = self.sale(1000)
        with meanwhile(f"UPDATE sales SET quantity = 400 WHERE id = {sid}"):
            self.ok(call("PUT", f"/api/sales/{sid}", "Admin", {"buyer": "Depot"}))
        self.assertEqual(run_sql("SELECT quantity, buyer FROM sales"), [{"quantity": 400, "buyer": "Depot"}])

    def test_growing_a_dispatch_uses_the_current_quantity(self):
        self.batch(1000)
        sid = self.sale(1000)
        with meanwhile(f"UPDATE sales SET quantity = 400 WHERE id = {sid}",
                       "INSERT INTO sales (product_type, quantity, price_per_unit, buyer, date) "
                       "VALUES ('Oil', 600, 0, 'Other', '2026-12-02')"):
            r = call("PUT", f"/api/sales/{sid}", "Admin", {"quantity": 1000})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(run_sql("SELECT SUM(quantity) AS n FROM sales"), [{"n": 1000}])

    def test_rename_does_not_restore_a_removed_role(self):
        with meanwhile("UPDATE users SET role = 'Buyer', is_active = 0, token_version = 1 WHERE id = 5"):
            self.ok(call("PUT", "/api/users/5", "Admin", {"name": "Renamed"}))
        self.assertEqual(run_sql("SELECT name, role, is_active, token_version FROM users WHERE id = 5"),
                         [{"name": "Renamed", "role": "Buyer", "is_active": 0, "token_version": 1}])


# ── M5: there is always an active Admin ───────────────────────────────────────
class LastAdmin(Base):
    def setUp(self):
        super().setUp()
        run_sql("UPDATE users SET role = 'Buyer' WHERE id = 6")                     # two Admins: 1 and 5

    def attempts(self):
        return (("PUT", "/api/users/1", {"role": "Buyer"}), ("PUT", "/api/users/1", {"is_active": False}),
                ("PATCH", "/api/users/1/status", {"is_active": False}), ("DELETE", "/api/users/1", None))

    def test_two_admins_removing_each_other(self):
        for change in ("role = 'Buyer'", "is_active = 0"):
            for method, url, body in self.attempts():
                with self.subTest(change=change, method=method, body=body):
                    self.setUp()
                    with meanwhile(f"UPDATE users SET {change} WHERE id = 5"):
                        r = call(method, url, "Admin2", body)
                    self.assertEqual(r.status_code, 403, r.text)
                    self.assertEqual(run_sql("SELECT role, is_active FROM users WHERE id = 1"),
                                     [{"role": "Admin", "is_active": 1}])

    def test_admin_removed_while_acting(self):
        """With a third Admin left the plant isn't locked out, but the removed one still may not act."""
        run_sql("UPDATE users SET role = 'Admin' WHERE id = 6")
        with meanwhile("UPDATE users SET role = 'Buyer' WHERE id = 5"):
            self.assertEqual(call("PUT", "/api/users/1", "Admin2", {"role": "Buyer"}).status_code, 403)

    def test_normal_changes_still_work(self):
        self.ok(call("PUT", "/api/users/5", "Admin", {"role": "Accountant"}))
        self.ok(call("PATCH", "/api/users/5/status", "Admin", {"is_active": False}))
        self.ok(call("DELETE", "/api/users/5", "Admin"))


# ── H6: production records after the goods are sold ───────────────────────────
class SoldProduction(Base):
    def test_batch_output_already_sold(self):
        bid = self.batch(100)
        self.sale(80)
        r = call("PUT", f"/api/batches/{bid}", "Admin", {"oil_output": 79.99})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("Oil", r.json()["message"])
        self.assertEqual(call("DELETE", f"/api/batches/{bid}", "Admin").status_code, 409)
        self.assertEqual(run_sql("SELECT oil_output FROM batches"), [{"oil_output": 100}])   # rolled back
        self.ok(call("PUT", f"/api/batches/{bid}", "Admin", {"oil_output": 80}))
        self.ok(call("PUT", f"/api/production/{bid}", "Admin", {"batch_number": "B-2"}))

    def test_unsold_batches_can_be_removed(self):
        done, planned = self.batch(100), self.batch(100, status="In-Progress")
        for bid in (planned, done):
            self.ok(call("DELETE", f"/api/batches/{bid}", "Admin"))

    def test_old_shortfall_can_be_repaired_not_deepened(self):
        bid = self.batch(100)
        self.sale(150)
        self.assertEqual(call("PUT", f"/api/batches/{bid}", "Admin", {"oil_output": 90}).status_code, 409)
        self.ok(call("PUT", f"/api/batches/{bid}", "Admin", {"oil_output": 120}))
        self.ok(call("PUT", f"/api/batches/{bid}", "Admin", {"batch_number": "B-2"}))

    def test_receipt_already_used(self):
        run_sql("INSERT INTO inventory (weight, type, date) VALUES (1000, 'Tyres', '2026-12-01')")
        self.batch(100, tyres=900)
        body = {"type": "Tyres", "date": "2026-12-01"}
        self.assertEqual(call("DELETE", "/api/inventory/1", "Admin").status_code, 409)
        self.assertEqual(call("PUT", "/api/inventory/1", "Admin", {**body, "weight": 899}).status_code, 409)
        self.assertEqual(run_sql("SELECT weight FROM inventory"), [{"weight": 1000}])
        self.ok(call("PUT", "/api/inventory/1", "Admin", {**body, "weight": 900}))

    def test_batches_may_still_be_logged_before_the_receipt(self):
        """Deliberate rule: the dashboard reports the tyre gap, logging isn't blocked."""
        self.ok(call("POST", "/api/batches", "Admin", {"batch_number": "B", "input_tyres": 900}), 201)

    def test_sold_while_the_batch_is_being_edited(self):
        bid = self.batch(100)
        with meanwhile("INSERT INTO sales (product_type, quantity, price_per_unit, buyer, date) "
                       "VALUES ('Oil', 100, 0, 'Other', '2026-12-02')"):
            r = call("PUT", f"/api/batches/{bid}", "Admin", {"oil_output": 1})
        self.assertEqual(r.status_code, 409, r.text)


# ── M2: selling exactly what is left ──────────────────────────────────────────
class ExactStock(Base):
    def test_last_litres_can_be_sold(self):
        self.batch(100.30)
        self.sale(100.20)
        body = {"product_type": "Oil", "quantity": 0.10, "buyer": "Walk-in", "date": "2026-12-02"}
        self.assertEqual(call("POST", "/api/sales", "Admin", {**body, "quantity": 0.11}).status_code, 400)
        self.ok(call("POST", "/api/sales", "Admin", body), 201)

    def test_order_for_the_rest_can_be_shipped(self):
        self.batch(110.30)
        self.sale(100.20)
        oid = self.order(payment="Paid", status="Accepted")
        run_sql("UPDATE bookings SET quantity = 10.10, invoice_id = 1 WHERE id = :i", {"i": oid})
        self.ok(call("PATCH", f"/api/bookings/{oid}/status", "Admin", {"status": "Shipped"}))

    def test_growing_a_dispatch_to_the_rest(self):
        self.batch(100.30)
        self.sale(100.10)
        sid = self.sale(0.10)
        self.ok(call("PUT", f"/api/sales/{sid}", "Admin", {"quantity": 0.20}))

    def test_stock_figures_are_whole_hundredths(self):
        from app.stock import current_stock
        self.batch(100.30)
        self.sale(100.20)
        with db.connection() as conn:
            self.assertEqual(current_stock(conn)["oil"], 0.1)


# ── M3: quantities are priced as they are stored ──────────────────────────────
class QuantityDecimals(Base):
    def test_orders(self):
        for quantity in (10.004, 0.004, "1000.0049"):
            r = call("POST", "/api/bookings", "Buyer", {"product_type": "Oil", "quantity": quantity})
            self.assertEqual(r.status_code, 400, (quantity, r.text))
            self.assertIn("2 decimal places", r.json()["message"])
        for quantity in (10.05, "0.01", 0.1 + 0.2):                                 # 0.30000000000000004 is 0.3
            self.ok(call("POST", "/api/bookings", "Buyer", {"product_type": "Oil", "quantity": quantity}), 201)
        for row in run_sql("SELECT quantity, unit_price, taxable_amount FROM bookings"):
            self.assertAlmostEqual(row["taxable_amount"], round(row["quantity"] * row["unit_price"] + 1e-9, 2))

    def test_plant_records(self):
        self.batch(100)
        run_sql("INSERT INTO inventory (weight, type, date) VALUES (1000, 'Tyres', '2026-12-01')")
        sid = self.sale(1)
        d = {"date": "2026-12-02"}
        for method, url, body in (
                ("POST", "/api/sales", {"product_type": "Oil", "quantity": 0.004, "buyer": "W", **d}),
                ("PUT", f"/api/sales/{sid}", {"quantity": 1.005}),
                ("POST", "/api/inventory", {"weight": 0.004, "type": "Tyres", **d}),
                ("PUT", "/api/inventory/1", {"weight": 1000.001, "type": "Tyres", **d}),
                ("POST", "/api/batches", {"input_tyres": 0.004}),
                ("PUT", "/api/batches/1", {"oil_output": 99.999})):
            with self.subTest(url=url, method=method):
                r = call(method, url, "Admin", body)
                self.assertEqual(r.status_code, 400, r.text)
                self.assertIn("2 decimal places", r.json()["message"])


# ── M4: one payment-method rule ───────────────────────────────────────────────
class PaymentMethod(Base):
    def create(self, **kw):
        return call("POST", "/api/bookings", "Buyer", {"product_type": "Oil", "quantity": 10, **kw})

    def test_method_must_be_offered(self):
        for method in ("Bank Transfer / NEFT", "Crypto", 5):
            for ref in ({}, {"payment_reference": "UTR123456"}):
                r = self.create(payment_method=method, **ref)
                self.assertEqual(r.status_code, 400, (method, r.text))
                self.assertIn("UPI, Cash", r.json()["message"])
        self.assertEqual(run_sql("SELECT id FROM bookings"), [])

    def test_bank_transfer_once_details_exist(self):
        for k, v in (("BANK_ACCOUNT_HOLDER", "X"), ("BANK_NAME", "X"), ("BANK_ACCOUNT_NO", "1"), ("BANK_IFSC", "X")):
            run_sql("INSERT INTO settings (setting_key, setting_value) VALUES (:k, :v)", {"k": k, "v": v})
        self.ok(self.create(payment_method="Bank Transfer / NEFT"), 201)

    def test_payment_date_is_kept(self):
        self.ok(self.create(payment_method=" Cash ", payment_reference="RCPT-0012"), 201)
        self.ok(self.create(), 201)
        paid, unpaid = run_sql("SELECT payment_method, payment_status, payment_date FROM bookings ORDER BY id")
        self.assertEqual((paid["payment_method"], paid["payment_status"]), ("Cash", "Pending Verification"))
        self.assertIsNotNone(paid["payment_date"])
        self.assertEqual((unpaid["payment_method"], unpaid["payment_date"]), ("UPI", None))


if __name__ == "__main__":
    unittest.main()
