"""All database reads and writes used by the API.

Purpose: Encapsulates parameterized SQL queries for product search/resolution, weekly sales history, singleton model/metrics caching, product deletion, and `user_history` audit logging.
Where used: Imported by `app.main`, `app.forecasts`, `app.training`, and `tests/test_database.py`.
Workflow role: Acts as the data-access layer between FastAPI/ML modules and the 10-table MySQL/TiDB `retail_stockout` schema.
"""
import json
import re
import threading
from datetime import datetime, timezone

from . import db
from .products import build_index, resolve_product, search_products

_model_cache = None
_model_lock = threading.Lock()


def _like(value: str) -> str:
    # Escape SQL LIKE wildcards (%, _, \) so user-typed punctuation is matched literally
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _ms(value: datetime) -> int:
    # Convert naive MySQL DATETIME (stored as UTC) into UTC epoch milliseconds
    return int(value.replace(tzinfo=timezone.utc).timestamp() * 1000)


def _codes_to_try(text_value: str) -> list:
    # Preserve order while deduplicating original and uppercase variants (e.g., '85123a' -> ['85123a', '85123A'])
    typed = text_value.strip()
    return list(dict.fromkeys([typed, typed.upper()]))


def search_products_db(query: str, limit: int = 10) -> list:
    q = query.strip().lower()
    if not q:
        return []
    tokens = [t for t in re.split(r"[^a-z0-9]+", q) if t]
    params = {"p": _like(q) + "%"}
    sql = ("SELECT code, name FROM products WHERE name <> '' "
           "AND (lower_name LIKE :p OR lower_code LIKE :p")
    if tokens:
        # Candidates start with the first word typed; products.search_products then checks every word.
        sql += " OR code IN (SELECT code FROM product_words WHERE word LIKE :w)"
        params["w"] = _like(tokens[0]) + "%"
    sql += ") LIMIT 200"  # Cap SQL candidate fetch at 200 rows before in-memory multi-word ranking
    return search_products(build_index(db.run(sql, **params)), query, limit)


def resolve_product_db(text_value: str) -> dict:
    typed = text_value.strip()
    if not typed:
        return {"status": "not_found"}
    for candidate in _codes_to_try(typed):
        rows = db.run("SELECT code FROM products WHERE code = :c LIMIT 1", c=candidate)
        if rows:
            return {"status": "found", "code": rows[0]["code"]}
    exact = db.run("SELECT code, name FROM products WHERE lower_name = :n AND name <> ''", n=typed.lower())
    if len(exact) == 1:
        return {"status": "found", "code": exact[0]["code"]}
    if len(exact) > 1:
        return {"status": "ambiguous", "matches": [{"code": r["code"], "name": r["name"]} for r in exact]}
    matches = search_products_db(typed, 10)
    if len(matches) == 1:
        return {"status": "found", "code": matches[0]["code"]}
    if len(matches) > 1:
        return {"status": "ambiguous", "matches": matches}
    return {"status": "not_found"}


def find_code(text_value: str):
    for candidate in _codes_to_try(text_value):
        rows = db.run("SELECT code FROM products WHERE code = :c LIMIT 1", c=candidate)
        if rows:
            return rows[0]["code"]
    return None


def get_product_name(code: str):
    rows = db.run("SELECT name FROM products WHERE code = :c LIMIT 1", c=code)
    return rows[0]["name"] if rows and rows[0]["name"] else None


def get_history_rows(code: str) -> list:
    rows = db.run("SELECT week, demand, unit_price FROM weekly_sales WHERE stock_code = :c ORDER BY week", c=code)
    return [{"week": _ms(r["week"]), "demand": float(r["demand"]), "unit_price": float(r["unit_price"])} for r in rows]


def get_all_history() -> dict:
    by_code: dict = {}
    for r in db.run("SELECT stock_code, week, demand, unit_price FROM weekly_sales ORDER BY stock_code, week"):
        by_code.setdefault(r["stock_code"], []).append(
            {"week": _ms(r["week"]), "demand": float(r["demand"]), "unit_price": float(r["unit_price"])})
    return by_code


def get_all_product_names() -> dict:
    return {r["code"]: (r["name"] or None) for r in db.run("SELECT code, name FROM products")}


def get_model() -> dict:
    # Lazily load and cache the 150-tree JSON model in memory so predictions don't hit MySQL every call
    global _model_cache
    with _model_lock:
        if _model_cache is None:
            rows = db.run("SELECT features, baseline, trees FROM model WHERE id = 1")
            if not rows:
                raise RuntimeError("Model not found in database. Run: python scripts/seed.py, or upload data on the Add data page.")
            features, trees = rows[0]["features"], rows[0]["trees"]
            # PyMySQL/SQLAlchemy may return JSON columns as str or pre-parsed Python objects depending on driver
            _model_cache = {
                "features": json.loads(features) if isinstance(features, str) else features,
                "baseline": float(rows[0]["baseline"]),
                "trees": json.loads(trees) if isinstance(trees, str) else trees,
            }
    return _model_cache


def clear_model_cache() -> None:
    global _model_cache
    with _model_lock:
        _model_cache = None


def get_metrics():
    rows = db.run("SELECT data FROM metrics WHERE id = 1")
    if not rows:
        return None
    data = rows[0]["data"]
    return json.loads(data) if isinstance(data, str) else data


def count_products() -> int:
    return db.run("SELECT COUNT(*) AS n FROM products")[0]["n"]


def delete_product(code: str) -> int:
    """Remove a product from every table. Returns how many sales lines were removed."""
    engine = db.get_engine()
    # Delete across all 4 product-related tables in a single atomic transaction
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM product_words WHERE code = %s", (code,))
        conn.exec_driver_sql("DELETE FROM products WHERE code = %s", (code,))
        conn.exec_driver_sql("DELETE FROM weekly_sales WHERE stock_code = %s", (code,))
        removed = conn.exec_driver_sql("DELETE FROM sales_lines WHERE stock_code = %s", (code,)).rowcount
    return removed


def save_user_prediction(entry: dict) -> None:
    db.execute(
        "INSERT INTO user_history (product_input, product_code, product_name, input_stock, stock_used, "
        "stock_source, predicted_demand, next_week, risk, created_at) VALUES "
        "(:product_input, :product_code, :product_name, :input_stock, :stock_used, :stock_source, "
        ":predicted_demand, :next_week, :risk, UTC_TIMESTAMP())",
        **entry,
    )


def list_user_predictions(limit: int = 50) -> list:
    n = max(1, min(int(limit or 50), 500))
    return db.run(
        "SELECT product_input, product_code, product_name, input_stock, stock_used, stock_source, "
        "predicted_demand, DATE_FORMAT(next_week, '%Y-%m-%d') AS next_week, risk, created_at "
        "FROM user_history ORDER BY created_at DESC, id DESC LIMIT :n",
        n=n,
    )
