"""Loads the files in data/ into MySQL. Use it for a quick start instead of uploading the Excel file.

Purpose: Reads pre-built `data/weekly_history.csv`, `data/products.json`, `data/model_trees.json`, and `data/metrics.json` and bulk-inserts them into MySQL.
Where used: Executed manually via CLI (`python scripts/seed.py`) during initial environment setup or database reset.
Workflow role: Initializes the database with 3,803 products, 205,362 weekly rows, and the 150-tree model in seconds without running Excel ingestion.

    python scripts/seed.py

It replaces the products, weekly sales, model and metrics. Run it on an empty database or to reset it.
"""
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sqlalchemy import text  # noqa: E402

from app import db  # noqa: E402
from app.config import DATA_DIR  # noqa: E402
from app.forecast import load_history_csv  # noqa: E402

BATCH = 1000


def main():
    history = load_history_csv(DATA_DIR / "weekly_history.csv")
    products_json = json.loads((DATA_DIR / "products.json").read_text(encoding="utf-8"))["products"]
    names = {p["code"]: p["name"] for p in products_json}
    model = json.loads((DATA_DIR / "model_trees.json").read_text(encoding="utf-8"))
    metrics = json.loads((DATA_DIR / "metrics.json").read_text(encoding="utf-8"))

    product_rows, word_rows, sales_rows = [], [], []
    for code, rows in history.items():
        name = names.get(code, "")
        lower = name.lower()
        product_rows.append({"code": code, "name": name, "lc": code.lower(), "ln": lower})
        # Tokenize product description into unique alphanumeric words for fast SQL prefix search
        for word in sorted({w for w in re.split(r"[^a-z0-9]+", lower) if w}):
            word_rows.append({"code": code, "word": word})
        for r in rows:
            # Convert epoch ms back to naive UTC datetime for MySQL DATETIME column
            sales_rows.append({"code": code, "week": datetime.fromtimestamp(r["week"] / 1000, tz=timezone.utc).replace(tzinfo=None),
                               "demand": r["demand"], "price": r["unit_price"]})

    print(f"Writing {len(product_rows)} products and {len(sales_rows)} weekly sales rows...")
    db.apply_schema()
    engine = db.get_engine()
    with engine.begin() as conn:  # Single atomic transaction for clean seed reset
        conn.exec_driver_sql("DELETE FROM product_words")
        conn.exec_driver_sql("DELETE FROM products")
        conn.exec_driver_sql("DELETE FROM weekly_sales")
        for rows, sql in (
            (product_rows, "INSERT INTO products (code, name, lower_code, lower_name) VALUES (:code, :name, :lc, :ln)"),
            (word_rows, "INSERT INTO product_words (code, word) VALUES (:code, :word)"),
        ):
            for start in range(0, len(rows), BATCH):
                conn.execute(text(sql), rows[start:start + BATCH])
        for start in range(0, len(sales_rows), BATCH):
            conn.execute(text("INSERT INTO weekly_sales (stock_code, week, demand, unit_price) "
                              "VALUES (:code, :week, :demand, :price)"), sales_rows[start:start + BATCH])
        # REPLACE INTO upserts singleton row id=1 for both model and metrics
        conn.execute(text("REPLACE INTO model (id, features, baseline, trees) VALUES (1, :f, :b, :t)"),
                     {"f": json.dumps(model["features"]), "b": model["baseline"], "t": json.dumps(model["trees"])})
        conn.execute(text("REPLACE INTO metrics (id, data) VALUES (1, :d)"), {"d": json.dumps(metrics)})
    print("Done. Database is ready.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Seeding failed: {exc}", file=sys.stderr)
        sys.exit(1)
