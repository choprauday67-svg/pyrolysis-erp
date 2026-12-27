"""Race checks with real parallel requests on a real PostgreSQL. Skipped unless a server is configured.

The other tests run on in-memory SQLite, which has one writer, so requests never overlap there.
Here a real uvicorn process serves the API and several clients send their requests at the same moment.

Run from backend_py/ against a LOCAL server (the test refuses any other host):

    docker run -d --rm --name erp-race-pg -e POSTGRES_PASSWORD=test -p 127.0.0.1:55440:5432 postgres:17
    set RACE_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55440/postgres
    .venv\\Scripts\\python -m unittest tests.test_race_postgres -v

It creates a database of its own (erp_race_...) and drops it at the end; existing databases are not
touched. RACE_ROUNDS sets the rounds per check (default 100). Results: docs/RACE_RESULTS.md.
"""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

URL = (os.environ.get("RACE_TEST_DATABASE_URL") or "").strip()
ROUNDS = int(os.environ.get("RACE_ROUNDS") or 100)
BACKEND = Path(__file__).resolve().parents[1]
SCHEMA = BACKEND.parent / "backend" / "schema.pg.sql"
CLIENTS = 10
OIL_STOCK = """
    SELECT (SELECT COALESCE(SUM(oil_output), 0) FROM batches WHERE status = 'Completed')
         - (SELECT COALESCE(SUM(quantity), 0) FROM sales WHERE product_type = 'Oil')
"""


@unittest.skipUnless(URL, "RACE_TEST_DATABASE_URL is not set")
class PostgresRaces(unittest.TestCase):
    """Every check counts the rounds that end in a state the business rules forbid. It must be 0."""

    @classmethod
    def setUpClass(cls):
        # Imported here, so a skipped run needs none of them. app.* is never imported in this
        # process: the other test files replace its database engine with a fake one.
        import httpx
        import jwt
        import psycopg
        from sqlalchemy.engine import make_url

        server = make_url(URL)
        if server.host not in ("127.0.0.1", "localhost", "::1") or {"host", "hostaddr", "service"} & set(server.query):
            raise RuntimeError("RACE_TEST_DATABASE_URL must point at a PostgreSQL server on this computer")
        cls.name = f"erp_race_{secrets.token_hex(4)}"
        admin_url = server.set(drivername="postgresql").render_as_string(hide_password=False)
        own_url = server.set(drivername="postgresql", database=cls.name).render_as_string(hide_password=False)

        cls.server = psycopg.connect(admin_url, autocommit=True)
        cls.addClassCleanup(cls.server.close)
        cls.server.execute(f"CREATE DATABASE {cls.name}")
        cls.addClassCleanup(cls.server.execute, f"DROP DATABASE IF EXISTS {cls.name} WITH (FORCE)")
        cls.db = psycopg.connect(own_url, autocommit=True)
        cls.addClassCleanup(cls.db.close)
        cls.db.execute(SCHEMA.read_text(encoding="utf-8"))

        secret = secrets.token_hex(32)
        cls.token = staticmethod(lambda user_id: jwt.encode(
            {"id": user_id, "role": "Admin", "tv": 0, "iat": int(time.time()), "exp": int(time.time()) + 3600},
            secret, algorithm="HS256"))

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ZOHO_", "PG")) and k != "VERCEL"}
        env |= {"DATABASE_URL": own_url, "JWT_SECRET": secret, "DISABLE_STARTUP_TASKS": "true",
                "ZOHO_ENABLED": "false", "NODE_ENV": "development"}
        log = tempfile.TemporaryFile()
        cls.addClassCleanup(log.close)
        api = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                                "--port", str(port), "--log-level", "error"],
                               cwd=BACKEND, env=env, stdout=log, stderr=subprocess.STDOUT)
        cls.addClassCleanup(api.wait)
        cls.addClassCleanup(api.terminate)

        cls.clients = [httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) for _ in range(CLIENTS)]
        for client in cls.clients:
            cls.addClassCleanup(client.close)
        deadline = time.monotonic() + 60
        while True:
            try:
                if cls.clients[0].get("/api/health").status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if api.poll() is not None or time.monotonic() > deadline:
                log.seek(0)
                raise RuntimeError("The API did not start:\n" + log.read().decode(errors="replace")[-2000:])
            time.sleep(0.2)

    def setUp(self):
        self.db.execute("TRUNCATE sales, batches, users RESTART IDENTITY CASCADE")
        self.admins = [self.db.execute(
            "INSERT INTO users (name, email, password, role) VALUES (%s, %s, 'x', 'Admin') RETURNING id",
            (name, f"{name}@race.test")).fetchone()[0] for name in ("first", "second")]
        self.batch = self.db.execute(
            "INSERT INTO batches (batch_number, input_tyres, oil_output, carbon_output, steel_output, gas_output, "
            "status, date) VALUES ('RACE-1', 1000, 100, 1, 1, 0, 'Completed', '2026-01-01') RETURNING id").fetchone()[0]

    def together(self, *calls):
        """Sends (method, path, user id, body) requests at the same moment; returns the status codes."""
        barrier, codes = threading.Barrier(len(calls)), [None] * len(calls)

        def send(i, method, path, user, body):
            barrier.wait()
            codes[i] = self.clients[i].request(method, path, json=body, headers={
                "Authorization": f"Bearer {self.token(user)}"}).status_code

        threads = [threading.Thread(target=send, args=(i, *call)) for i, call in enumerate(calls)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # A crash or a refused login would also leave the data intact, and prove nothing.
        self.assertFalse([c for c in codes if c is None or c >= 500 or c == 401], codes)
        self.assertTrue([c for c in codes if c < 300], codes)
        return codes

    def value(self, sql, *params):
        return self.db.execute(sql, params or None).fetchone()[0]

    def finish(self, what, bad):
        print(f"\n{what}: {bad} of {ROUNDS} rounds", flush=True)
        self.assertEqual(bad, 0, what)

    def dispatch(self, quantity):
        self.db.execute("DELETE FROM sales")
        return self.value("INSERT INTO sales (product_type, quantity, price_per_unit, buyer, date) "
                          "VALUES ('Oil', %s, 1, 'Race test', '2026-01-02') RETURNING id", quantity)

    def test_batch_cut_during_a_sale(self):
        """100 in stock: 80 are sold while the batch is corrected from 100 to 50."""
        bad, admin = 0, self.admins[0]
        for _ in range(ROUNDS):
            self.db.execute("DELETE FROM sales")
            self.db.execute("UPDATE batches SET oil_output = 100")
            self.together(
                ("POST", "/api/sales", admin, {"product_type": "Oil", "quantity": 80, "buyer": "Race test",
                                               "date": "2026-01-02"}),
                ("PUT", f"/api/batches/{self.batch}", admin, {"oil_output": 50}))
            bad += self.value(OIL_STOCK) < 0
        self.finish("Negative stock, batch cut during a sale", bad)

    def test_parallel_edits_of_one_dispatch(self):
        """100 in stock, 90 dispatched: two edits to 10 and eight to 150 arrive together."""
        bad, admin = 0, self.admins[0]
        for _ in range(ROUNDS):
            path = f"/api/sales/{self.dispatch(90)}"
            self.together(*[("PUT", path, admin, {"quantity": q}) for q in [10] * 2 + [150] * 8])
            bad += self.value(OIL_STOCK) < 0
        self.finish("Negative stock, 10 parallel edits of one dispatch", bad)

    def test_parallel_new_sales(self):
        """100 in stock: ten sales of 30 arrive together, so exactly three fit."""
        bad, admin = 0, self.admins[0]
        for _ in range(ROUNDS):
            self.db.execute("DELETE FROM sales")
            codes = self.together(*[("POST", "/api/sales", admin, {
                "product_type": "Oil", "quantity": 30, "buyer": "Race test", "date": "2026-01-02"})] * CLIENTS)
            bad += self.value(OIL_STOCK) < 0 or codes.count(201) != 3
        self.finish("Oversold, 10 parallel new sales", bad)

    def test_last_two_admins_deactivate_each_other(self):
        bad, (first, second) = 0, self.admins
        for _ in range(ROUNDS):
            self.db.execute("UPDATE users SET is_active = 1, role = 'Admin', token_version = 0")
            self.together(("PATCH", f"/api/users/{second}/status", first, {"is_active": False}),
                          ("PATCH", f"/api/users/{first}/status", second, {"is_active": False}))
            bad += self.value("SELECT COUNT(*) FROM users WHERE role = 'Admin' AND is_active = 1") == 0
        self.finish("No active Admin left", bad)


if __name__ == "__main__":
    unittest.main()
