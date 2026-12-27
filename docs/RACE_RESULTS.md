# Race checks on PostgreSQL: results

Measured on 27 December 2026 with [`test_race_postgres.py`](../backend_py/tests/test_race_postgres.py):
a real uvicorn process, parallel HTTP requests released at the same moment, 100 rounds per check,
PostgreSQL 17.12 in Docker, Python 3.11.9 on Windows.

A round is bad when it ends in a state the business rules forbid.

| Check | Before (`09091a7`) | After (`2e44024`) |
|---|---|---|
| Negative stock: a batch is cut from 100 to 50 while 80 are sold | 100 of 100 | **0 of 100** |
| Negative stock: 10 parallel edits of one dispatch | 100 of 100 | **0 of 100** |
| No Admin left: the last two Admins deactivate each other | 100 of 100 | **0 of 100** |
| Overselling: 10 parallel new sales (control) | 0 of 100 | 0 of 100 |

## How to read this

- The checks force the requests to overlap. 100 of 100 is how often the old code failed under that
  overlap, not how often it would fail in normal use.
- In the first check the old code compared a batch cut with nothing at all, so it also failed when the
  sale came first. The second and third are pure races: one after the other, the requests were safe.
- New sales already took the `stock` lock before the fixes. That row shows the check doesn't simply
  fail on everything.
- Not covered here: order shipping, invoice numbering and payment verification.

## Run it again

Needs a PostgreSQL server on the same computer; the test refuses any other host. It creates its own
database and drops it afterwards. From `backend_py`:

```bat
docker run -d --rm --name erp-race-pg -e POSTGRES_PASSWORD=test -p 127.0.0.1:55440:5432 postgres:17
set RACE_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55440/postgres
.venv\Scripts\python -m unittest tests.test_race_postgres -v
docker stop erp-race-pg
```

Without `RACE_TEST_DATABASE_URL` its 4 tests are skipped, as they are in GitHub Actions. To repeat the
"before" column, copy the test file into a checkout of `09091a7`.
