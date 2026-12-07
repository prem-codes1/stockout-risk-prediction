"""Adds sales data to MySQL and retrains the model, using little memory.

Purpose: Streams uploaded `.xlsx`/`.csv` files in 20,000-row chunks, deduplicates `sales_lines`, enforces 2-year window safeguards, builds era-aware weekly grids, atomically swaps MySQL tables, and retrains `HistGradientBoostingRegressor`.
Where used: Lazy-imported by `app.main` inside background worker threads (`run_upload`, `run_rebuild`, `run_retrain_after_delete`).
Workflow role: Executes stages 2–5 (`read`, `ingest`, `aggregate`, `train`) of the Add Data / Delete Product pipeline without blocking API requests.

Each sales line is identified by invoice number, product code and exact invoice date.
- A line with a new key is added.
- A line with a known key and a changed value (quantity, price, description, customer, country) updates the stored line.
- An identical line is skipped.
After each upload only the newest 2 years of sales are kept.
"""
import gc
import hashlib  # noqa: F401  (kept for compatibility)
import json
import math
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
from sqlalchemy import text

from . import db, store
from .config import ORIGINAL_XLSX, ROOT

sys.path.insert(0, str(ROOT / "scripts"))
from retrain import FEATURES, MIN_HISTORY_WEEKS, WINDOW_WEEKS, build_weekly_table, is_product, new_model  # noqa: E402

COLUMNS = ["InvoiceNo", "StockCode", "Description", "Quantity", "InvoiceDate", "UnitPrice", "CustomerID", "Country"]
KEY_COLUMNS = ["InvoiceNo", "StockCode", "InvoiceDate"]
CHUNK_ROWS = 20000
BATCH = 10000
LOADED_MARKER = "sales_lines_loaded"
FULL_DATA_MIN_ROWS = 100000  # an upload this large is treated as the full Online Retail data
NOT_LOADED_MESSAGE = ("The full Online Retail data is not in the database yet. Upload the full "
                      "Online Retail.xlsx file first. Until then, changes are paused so no data is lost.")

INSERT_SQL = ("INSERT INTO sales_lines (invoice_no, stock_code, invoice_date, description, quantity, unit_price, "
              "customer_id, country, week) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)")
UPDATE_SQL = ("UPDATE sales_lines SET description = %s, quantity = %s, unit_price = %s, customer_id = %s, "
              "country = %s, week = %s WHERE invoice_no = %s AND stock_code = %s AND invoice_date = %s")


def finite(values: dict) -> dict:
    return {k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in values.items()}


# ---------- reading the file in chunks ----------

def _check_columns(df: pd.DataFrame) -> pd.DataFrame:
    missing = [c for c in COLUMNS if c not in df.columns]
    if missing:
        raise ValueError("The file is missing these columns: " + ", ".join(missing))
    return df[COLUMNS]


def read_chunks(path):
    """Yields DataFrames of CHUNK_ROWS rows each, with the Online Retail columns."""
    if str(path).lower().endswith(".csv"):
        for chunk in pd.read_csv(path, dtype={"InvoiceNo": str, "StockCode": str, "CustomerID": str},
                                 chunksize=CHUNK_ROWS, encoding_errors="replace"):
            yield _check_columns(chunk)
        return

    from openpyxl import load_workbook  # streams the sheet row by row
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = workbook.active.iter_rows(values_only=True)
        header = [str(h).strip() if h is not None else "" for h in next(rows)]
        missing = [c for c in COLUMNS if c not in header]
        if missing:
            raise ValueError("The file is missing these columns: " + ", ".join(missing))
        positions = [header.index(c) for c in COLUMNS]
        buffer = []
        for row in rows:
            buffer.append([row[i] for i in positions])
            if len(buffer) >= CHUNK_ROWS:
                yield pd.DataFrame(buffer, columns=COLUMNS)
                buffer = []
        if buffer:
            yield pd.DataFrame(buffer, columns=COLUMNS)
    finally:
        workbook.close()


def _customer(value):
    if value is None or pd.isna(value):
        return None
    text_value = str(value).strip()
    try:
        number = float(text_value)
        if number.is_integer():
            return str(int(number))
    except ValueError:
        pass
    return text_value or None


def clean(df: pd.DataFrame) -> pd.DataFrame:
    """Same rules as scripts/retrain.py: valid rows, product codes only, weeks starting on Monday."""
    df = df.copy()
    df["InvoiceNo"] = df["InvoiceNo"].astype(str).str.strip()
    df["InvoiceDate"] = pd.to_datetime(df["InvoiceDate"], errors="coerce")
    df["Quantity"] = pd.to_numeric(df["Quantity"], errors="coerce")
    df["UnitPrice"] = pd.to_numeric(df["UnitPrice"], errors="coerce")
    df = df.dropna(subset=["InvoiceNo", "InvoiceDate", "StockCode", "Quantity", "UnitPrice"])
    df["StockCode"] = df["StockCode"].astype(str).str.strip().str.upper()
    df = df[df["StockCode"].map(is_product)].copy()
    df["Description"] = df["Description"].fillna("").astype(str)
    df["Country"] = df["Country"].fillna("").astype(str)
    df["CustomerID"] = df["CustomerID"].map(_customer)
    df["Week"] = df["InvoiceDate"].dt.to_period("W-SUN").dt.start_time
    return df


# ---------- sales lines table ----------

def _existing_lines(engine, keys: list) -> dict:
    """Stored lines for these keys: {(invoice, product, date): (description, quantity, price, customer, country, week)}"""
    found = {}
    # Query composite primary keys in 500-key batches to stay well below MySQL max_allowed_packet limits
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        placeholders = ",".join(["(%s, %s, %s)"] * len(chunk))
        params = [value for key in chunk for value in key]  # Flatten list of 3-tuples for SQL IN clause
        with engine.connect() as conn:
            rows = conn.exec_driver_sql(
                "SELECT invoice_no, stock_code, invoice_date, description, quantity, unit_price, customer_id, country, week "
                f"FROM sales_lines WHERE (invoice_no, stock_code, invoice_date) IN ({placeholders})", tuple(params)).fetchall()
        for r in rows:
            found[(r[0], r[1], r[2])] = (r[3], float(r[4]), float(r[5]), r[6], r[7], r[8])
    return found


def _store_lines(df: pd.DataFrame):
    """Adds new lines and updates changed ones. Returns (added, updated)."""
    if df.empty:
        return 0, 0
    df = df.drop_duplicates(subset=KEY_COLUMNS, keep="last")  # same invoice, product and date: last line wins
    engine = db.get_engine()
    added = updated = 0
    for start in range(0, len(df), BATCH):
        part = df.iloc[start:start + BATCH]
        records = {}
        for row in part.itertuples(index=False):
            key = (row.InvoiceNo, row.StockCode, row.InvoiceDate.to_pydatetime())
            customer = None if (row.CustomerID is None or pd.isna(row.CustomerID)) else row.CustomerID
            records[key] = (row.Description, float(row.Quantity), float(row.UnitPrice),
                            customer, row.Country or None, row.Week.to_pydatetime())
        existing = _existing_lines(engine, list(records))
        inserts, updates = [], []
        for key, values in records.items():
            if key not in existing:
                inserts.append((*key, *values))
            elif existing[key] != values:
                updates.append((*values, *key))
        with engine.begin() as conn:
            if inserts:
                conn.exec_driver_sql(INSERT_SQL, inserts)
            if updates:
                conn.exec_driver_sql(UPDATE_SQL, updates)
        added += len(inserts)
        updated += len(updates)
    return added, updated


def original_loaded() -> bool:
    return _marker_set()


def _marker_set() -> bool:
    return bool(db.run("SELECT v FROM app_state WHERE k = :k", k=LOADED_MARKER))


def _set_marker() -> None:
    db.execute("REPLACE INTO app_state (k, v) VALUES (:k, '1')", k=LOADED_MARKER)


def _ensure_original(progress) -> None:
    """Load the original Online Retail file once. Safe to repeat: existing lines are only updated if they changed."""
    if _marker_set() or not ORIGINAL_XLSX.exists():
        return
    progress("First update: loading the original Online Retail data (this takes a while)...", stage="ingest", percent=14)
    added = 0
    for number, chunk in enumerate(read_chunks(ORIGINAL_XLSX), 1):
        new, _ = _store_lines(clean(chunk))
        added += new
        progress(f"Loading the original data... part {number}", stage="ingest", percent=min(42, 14 + number))
    progress(f"Original data loaded: {added:,} new rows.", stage="ingest", percent=44)
    _set_marker()


MIN_RETAINED_WEEKS = 12
MAX_GAP_DAYS = 180


def _keep_only_window(progress, prev_max=None) -> None:
    """Keep only the newest 2 years of sales, unless doing so would wipe out historical data."""
    newest = db.run("SELECT MAX(week) AS newest FROM sales_lines")[0]["newest"]
    if newest is None:
        return
    # Safeguard 1: if uploaded dates jump >180 days ahead (e.g., 2026 data added to 2011 history), skip trimming
    if prev_max is not None and (newest - prev_max) > timedelta(days=MAX_GAP_DAYS):
        progress(
            f"Preserved historical data (uploaded dates are > {MAX_GAP_DAYS} days ahead of existing history).",
            stage="ingest",
            percent=58,
        )
        return
    cutoff = newest - timedelta(weeks=WINDOW_WEEKS - 1)
    remaining_weeks = db.run(
        "SELECT COUNT(DISTINCT week) AS n FROM sales_lines WHERE week >= :cutoff",
        cutoff=cutoff,
    )[0]["n"]
    # Safeguard 2: never trim if fewer than 12 distinct weeks would remain for lag-feature training
    if remaining_weeks < MIN_RETAINED_WEEKS:
        progress(
            f"Preserved historical data (trimming would leave only {remaining_weeks} weeks; at least {MIN_RETAINED_WEEKS} required).",
            stage="ingest",
            percent=58,
        )
        return
    removed = db.execute("DELETE FROM sales_lines WHERE week < :cutoff", cutoff=cutoff)
    if removed:
        progress(f"Removed {removed:,} sales lines older than 2 years (before {cutoff:%Y-%m-%d}).", stage="ingest", percent=58)


# ---------- weekly sales, names and products ----------

def _weekly_input_from_db(engine) -> pd.DataFrame:
    raw = pd.read_sql(text(
        "SELECT stock_code AS StockCode, week AS Week, SUM(quantity) AS Quantity, AVG(unit_price) AS UnitPrice "
        "FROM sales_lines WHERE quantity > 0 AND unit_price > 0 GROUP BY stock_code, week"), engine)
    raw["Week"] = pd.to_datetime(raw["Week"])
    return raw


def _names_from_db(engine) -> dict:
    rows = pd.read_sql(text(
        "SELECT stock_code AS StockCode, description AS Description, COUNT(*) AS n "
        "FROM sales_lines GROUP BY stock_code, description"), engine)
    rows["Description"] = rows["Description"].fillna("").str.strip()
    rows = rows[(rows["Description"] != "") & (rows["Description"] == rows["Description"].str.upper())]
    best = rows.sort_values(["StockCode", "n"], ascending=[True, False]).drop_duplicates("StockCode")
    return dict(zip(best["StockCode"], best["Description"]))


def _write_products(codes: list, names: dict) -> list:
    import re
    existing = {r["code"] for r in db.run("SELECT code FROM products")}
    product_rows, word_rows = [], []
    for code in codes:
        name = names.get(code, "")
        lower = name.lower()
        product_rows.append((code, name, code.lower(), lower))
        word_rows.extend((code, w) for w in sorted({w for w in re.split(r"[^a-z0-9]+", lower) if w}))

    engine = db.get_engine()
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE IF EXISTS products_new")
        conn.exec_driver_sql("DROP TABLE IF EXISTS product_words_new")
        conn.exec_driver_sql("CREATE TABLE products_new LIKE products")
        conn.exec_driver_sql("CREATE TABLE product_words_new LIKE product_words")
        for start in range(0, len(product_rows), BATCH):
            conn.exec_driver_sql("INSERT INTO products_new (code, name, lower_code, lower_name) VALUES (%s, %s, %s, %s)",
                                 product_rows[start:start + BATCH])
        for start in range(0, len(word_rows), BATCH):
            conn.exec_driver_sql("INSERT INTO product_words_new (code, word) VALUES (%s, %s)",
                                 word_rows[start:start + BATCH])
        # Atomic shadow-table swap: readers never see a partially populated or empty table
        conn.exec_driver_sql("RENAME TABLE products TO products_old, products_new TO products, "
                             "product_words TO product_words_old, product_words_new TO product_words")
        conn.exec_driver_sql("DROP TABLE products_old")
        conn.exec_driver_sql("DROP TABLE product_words_old")
    return [c for c in codes if c not in existing]


def _write_weekly_sales(table: pd.DataFrame) -> None:
    engine = db.get_engine()
    sql = "INSERT INTO weekly_sales_new (stock_code, week, demand, unit_price) VALUES (%s, %s, %s, %s)"
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE IF EXISTS weekly_sales_new")
        conn.exec_driver_sql("CREATE TABLE weekly_sales_new LIKE weekly_sales")
        for start in range(0, len(table), BATCH):
            part = table.iloc[start:start + BATCH]
            records = [(s, w.to_pydatetime(), float(d), float(p))
                       for s, w, d, p in zip(part["StockCode"], part["Week"], part["Demand"], part["UnitPrice"])]
            conn.exec_driver_sql(sql, records)
        conn.exec_driver_sql("RENAME TABLE weekly_sales TO weekly_sales_old, weekly_sales_new TO weekly_sales")
        conn.exec_driver_sql("DROP TABLE weekly_sales_old")


# ---------- training ----------

def make_training_rows(table: pd.DataFrame) -> pd.DataFrame:
    """Same features as scripts/retrain.py, built with arrays (one block per product)."""
    parts = []
    for code, group in table.groupby("StockCode", sort=False):
        demand = group["Demand"].to_numpy(dtype=float)
        price = group["UnitPrice"].to_numpy(dtype=float)
        n = len(demand)
        k = MIN_HISTORY_WEEKS
        if n <= k:
            continue
        # Vectorized zero-copy sliding window view: produces (n - k, k) matrix of 8-week lookbacks
        windows = np.lib.stride_tricks.sliding_window_view(demand, k)[: n - k]
        last4 = windows[:, -4:]
        weeks = pd.DatetimeIndex(group["Week"].to_numpy())[k:]
        parts.append(pd.DataFrame({
            "StockCode": code,
            "Week": weeks,
            "lag_1": windows[:, -1], "lag_2": windows[:, -2], "lag_3": windows[:, -3], "lag_4": windows[:, -4],
            "rolling_mean_4": last4.mean(axis=1),
            "rolling_std_4": last4.std(axis=1, ddof=1),  # Sample std (ddof=1) to match pandas & statistics.stdev
            "rolling_mean_8": windows.mean(axis=1),
            "month": weeks.month.to_numpy(),
            "week_of_year": weeks.isocalendar().week.to_numpy(),
            "UnitPrice": price[k - 1: n - 1],  # Prior week's price avoids leaking target week's price
            "Demand": demand[k:],
        }))
    if not parts:
        raise ValueError(
            f"Not enough weekly history to train lag features: at least {MIN_HISTORY_WEEKS + 1} weeks "
            "of sales history are required for at least one product."
        )
    return pd.concat(parts, ignore_index=True)


def _model_to_dict(model) -> dict:
    trees = []
    for predictors in model._predictors:
        trees.append([{
            "leaf": bool(n["is_leaf"]),
            "v": float(n["value"]),
            "f": int(n["feature_idx"]),
            "t": float(n["num_threshold"]),
            "miss_left": bool(n["missing_go_to_left"]),
            "l": int(n["left"]),
            "r": int(n["right"]),
        } for n in predictors[0].nodes])
    return {"features": FEATURES, "baseline": float(model._baseline_prediction[0][0]), "trees": trees}


def _rebuild_and_train(progress) -> dict:
    engine = db.get_engine()
    _ensure_original(progress)
    if not _marker_set():
        raise ValueError(NOT_LOADED_MESSAGE)
    progress("Adding up weekly sales in the database...", stage="aggregate", percent=64)
    raw = _weekly_input_from_db(engine)
    if raw.empty:
        raise ValueError("There is no sales data in the database. Upload a file first.")
    table = build_weekly_table(raw)
    # Products whose sales are all older than the training window have no price in it.
    average_price = raw.groupby("StockCode")["UnitPrice"].mean()
    table["UnitPrice"] = table["UnitPrice"].fillna(table["StockCode"].map(average_price)).fillna(0.0)
    names = _names_from_db(engine)
    codes = sorted(table["StockCode"].unique())
    del raw

    progress(f"Saving {len(codes):,} products...", stage="aggregate", percent=70)
    new_products = _write_products(codes, names)
    progress("Saving weekly sales...", stage="aggregate", percent=76)
    _write_weekly_sales(table)

    progress("Training evaluation model...", stage="train", percent=82)
    data_from = table["Week"].min().strftime("%Y-%m-%d")
    data_to = table["Week"].max().strftime("%Y-%m-%d")
    train_rows = make_training_rows(table)
    del table
    gc.collect()
    weeks = sorted(train_rows["Week"].unique())
    if len(weeks) < 9 or train_rows.empty:
        raise ValueError(
            f"Not enough weekly history to train the model (at least {MIN_HISTORY_WEEKS + 1} weeks "
            "of sales history are required)."
        )
    cutoff = weeks[-8]
    train = train_rows[train_rows["Week"] < cutoff]
    test = train_rows[train_rows["Week"] >= cutoff]
    model = new_model().fit(train[FEATURES], train["Demand"])
    pred = np.maximum(model.predict(test[FEATURES]), 0)
    mae = float(np.mean(np.abs(pred - test["Demand"])))
    baseline = float(np.mean(np.abs(test["rolling_mean_4"] - test["Demand"])))
    del model, pred, train, test
    gc.collect()
    progress("Fitting final production model...", stage="train", percent=91)
    final = new_model().fit(train_rows[FEATURES], train_rows["Demand"])
    model_doc = _model_to_dict(final)
    del train_rows, final
    gc.collect()
    progress("Saving retrained model and metrics...", stage="train", percent=97)

    now = datetime.now(timezone.utc)
    metrics = {
        "mae_model": round(mae, 2),
        "mae_4week_average": round(baseline, 2),
        "test_weeks": 8,
        "data_from": data_from,
        "data_to": data_to,
        "products": len(codes),
        "products_named": sum(1 for c in codes if names.get(c)),
        "trained_on": now.strftime("%Y-%m-%d"),
    }
    with engine.begin() as conn:
        conn.execute(text("REPLACE INTO model (id, features, baseline, trees) VALUES (1, :f, :b, :t)"),
                     {"f": json.dumps(model_doc["features"]), "b": model_doc["baseline"],
                      "t": json.dumps(model_doc["trees"])})
        conn.execute(text("REPLACE INTO metrics (id, data) VALUES (1, :d)"), {"d": json.dumps(finite(metrics))})
    store.clear_model_cache()
    return {"metrics": metrics, "total_products": len(codes), "new_products": len(new_products)}


def run_upload(path: str, file_name: str, progress) -> dict:
    db.apply_schema()
    progress("Reading and validating the uploaded file...", stage="read", percent=14)
    _ensure_original(progress)
    prev_max = db.run("SELECT MAX(week) AS newest FROM sales_lines")[0]["newest"]

    rows_in_file = added_total = updated_total = 0
    for number, chunk in enumerate(read_chunks(path), 1):
        cleaned = clean(chunk)
        rows_in_file += len(cleaned)
        added, updated = _store_lines(cleaned)
        added_total += added
        updated_total += updated
        progress(f"Adding and updating rows... part {number}, {rows_in_file:,} valid rows read",
                 stage="ingest", percent=min(55, 22 + number * 3))
    if rows_in_file == 0:
        raise ValueError("No valid product rows were found. Check the StockCode, InvoiceDate, Quantity and UnitPrice columns.")
    if rows_in_file >= FULL_DATA_MIN_ROWS:
        _set_marker()
    progress(f"{added_total:,} new rows added, {updated_total:,} rows updated, "
             f"{rows_in_file - added_total - updated_total:,} unchanged rows skipped.",
             stage="ingest", percent=56)
    _keep_only_window(progress, prev_max=prev_max)

    trained = _rebuild_and_train(progress)
    result = {
        "kind": "upload",
        "rows_in_file": int(rows_in_file),
        "rows_added": int(added_total),
        "rows_updated": int(updated_total),
        "duplicates_skipped": int(rows_in_file - added_total - updated_total),
        "new_products": int(trained["new_products"]),
        "total_products": int(trained["total_products"]),
        "mae_model": trained["metrics"]["mae_model"],
    }
    db.execute(
        "INSERT INTO uploads (file_name, rows_in_file, rows_added, duplicates_skipped, new_products, "
        "total_products, mae_model, created_at) VALUES (:fn, :rf, :ra, :ds, :np, :tp, :mae, UTC_TIMESTAMP())",
        fn=file_name[:255], rf=result["rows_in_file"], ra=result["rows_added"], ds=result["duplicates_skipped"],
        np=result["new_products"], tp=result["total_products"], mae=result["mae_model"],
    )
    return result


def run_rebuild(progress) -> dict:
    progress("Rebuilding the products, sales and model...")
    trained = _rebuild_and_train(progress)
    return {"kind": "cleanup", "total_products": trained["total_products"],
            "mae_model": trained["metrics"]["mae_model"]}


def run_retrain_after_delete(code: str, name, progress) -> dict:
    progress("Retraining the model without this product...")
    trained = _rebuild_and_train(progress)
    return {"kind": "delete", "deleted_code": code, "deleted_name": name,
            "total_products": trained["total_products"], "mae_model": trained["metrics"]["mae_model"]}
