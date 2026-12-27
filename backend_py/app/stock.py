"""Current stock — the only implementation (ported from getCurrentStock() in
the removed backend/services/inventoryService.js).

Commodity stock = Σ outputs of Completed batches − Σ sales of that commodity;
tyre stock = Σ inventory receipts − Σ batch consumption − tyres sold.
Used by order shipping (app/routers/bookings.py, under the 'stock' advisory
lock) and by the dashboard (app/routers/dashboard.py: /stats and
/production-kpis). Phase 5 step 7 removed the Node copy, so shipping checks
and the dashboard always agree. Quantities are added and subtracted as whole
hundredths (the columns are NUMERIC(12,2)): in doubles 100.30 - 100.20 is
0.0999…, which refused the sale of the last 0.10.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Connection

from .db import advisory_lock
from .intl import to_locale_string_en_in
from .money import to_paise
from .sqlcompat import execute

# Finished goods: stock key → (name shown, the product_type names it is sold under).
PRODUCTS = {
    "oil": ("Oil", ("Oil", "Pyrolysis Oil")),
    "carbon": ("Carbon Black", ("Carbon Black",)),
    "steel": ("Steel", ("Steel Wire", "Steel", "Recovered Steel Wire", "Scrap Steel Wire")),
    "gas": ("Gas", ("Gas",)),
}
TYRES = "tyres"


def hundredths(quantity: Any) -> int:
    return int(to_paise(quantity))


def is_short(available: Any, required: Any) -> bool:
    """available < required, compared as they are stored (2 decimals)."""
    return hundredths(available) < hundredths(required)


def _balances(conn: Connection) -> dict[str, int]:
    """Stock in hundredths, below 0 when more went out than was recorded in."""
    prod = execute(conn, """
    SELECT
      COALESCE(SUM(oil_output),    0) AS oil,
      COALESCE(SUM(carbon_output), 0) AS carbon,
      COALESCE(SUM(steel_output),  0) AS steel,
      COALESCE(SUM(gas_output),    0) AS gas
    FROM batches WHERE status = 'Completed'
  """)[0]
    sales_rows = execute(conn, "SELECT product_type, COALESCE(SUM(quantity), 0) AS sold FROM sales GROUP BY product_type")
    sold = {s["product_type"]: hundredths(s["sold"]) for s in sales_rows}
    out = {key: hundredths(prod[key]) - sum(sold.get(name, 0) for name in names)
           for key, (_, names) in PRODUCTS.items()}

    inv_row = execute(conn, "SELECT COALESCE(SUM(weight),      0) AS total_in   FROM inventory")
    used_row = execute(conn, "SELECT COALESCE(SUM(input_tyres), 0) AS total_used FROM batches WHERE status IN "
                             "('In-Progress','Completed')")
    out[TYRES] = hundredths(inv_row[0]["total_in"]) - hundredths(used_row[0]["total_used"]) - sold.get("Tyres", 0)
    return out


def current_stock(conn: Connection) -> dict:
    balance = _balances(conn)
    return {**{key: max(0, n) / 100 for key, n in balance.items()},
            "tyreDataGap": balance[TYRES] < 0, "rawTyre": balance[TYRES] / 100}


class StockTaken(Exception):
    """A change to production or receipts would leave less than what already went out."""


class StockGuard:
    """Audit H6. Takes the 'stock' lock (so create it before reading the row to change); after the
    change, check() raises StockTaken, which must leave the transaction so that it rolls back.
    A shortfall that was already there can be made smaller, never bigger."""

    def __init__(self, conn: Connection):
        advisory_lock(conn, "stock")
        self._conn, self._before = conn, _balances(conn)

    def check(self, keys) -> None:
        after = _balances(self._conn)
        for key in keys:
            if after[key] < 0 and after[key] < self._before[key]:
                name, unit = ("Tyres", "kg") if key == TYRES else (PRODUCTS[key][0], "L" if key == "oil" else
                                                                   "m³" if key == "gas" else "kg")
                gone = "used in batches or sold" if key == TYRES else "sold"
                raise StockTaken(f"{name}: {to_locale_string_en_in(-after[key] / 100)} {unit} more has already been {gone} than this "
                                 "change would leave. Correct those records first.")
