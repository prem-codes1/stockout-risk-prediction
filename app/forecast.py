"""Next-week forecast and stockout risk. Standard library only.

Purpose: Builds the 10 lag/rolling/seasonal/price features, traverses exported JSON decision trees (`_tree_output`), and classifies HIGH/MEDIUM/LOW stockout risk.
Where used: Imported by `app.main` (`/predict`, `/history/{product}`), `app.forecasts`, `scripts/seed.py`, and `tests/test_forecast.py`.
Workflow role: Executes pure-Python ML inference in the request path without loading `pandas` or `scikit-learn` into memory.
Python port of the earlier JavaScript forecast. It produces the same numbers as the
original scikit-learn model (checked against tests/fixtures.json).
"""
import csv
import json
import math
import statistics
from datetime import datetime, timezone

DAY_MS = 24 * 60 * 60 * 1000  # Milliseconds in one day; weeks are represented as UTC epoch ms
MIN_HISTORY_WEEKS = 8  # Minimum lookback window required to compute rolling_mean_8 and 4-week lags


def parse_date_ms(text: str) -> int:
    # Convert YYYY-MM-DD string to UTC midnight epoch milliseconds for deterministic date math
    day = datetime.strptime(text.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(day.timestamp() * 1000)


def ms_to_date(ms: int) -> str:
    # Format UTC epoch milliseconds back into ISO YYYY-MM-DD date string
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def load_history_csv(path) -> dict:
    """weekly_history.csv -> {StockCode: [{week (ms), demand, unit_price}, ...] oldest first}"""
    by_code: dict = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            code = row["StockCode"].strip()
            by_code.setdefault(code, []).append({
                "week": parse_date_ms(row["Week"]),
                "demand": float(row["Demand"]),
                "unit_price": float(row["UnitPrice"]),
            })
    # Sort each product's rows chronologically so negative-index slicing ([-1], [-4:]) is accurate
    for rows in by_code.values():
        rows.sort(key=lambda r: r["week"])
    return by_code


def load_model_json(path) -> dict:
    # Load serialized HistGradientBoostingRegressor JSON artifact (features, baseline, trees)
    with open(path, encoding="utf-8") as f:
        model = json.load(f)
    return {"features": model["features"], "baseline": model["baseline"], "trees": model["trees"]}


def iso_week(ms: int) -> int:
    """ISO week number (same as pandas' isocalendar().week)."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isocalendar()[1]


def build_features(rows: list, next_week_ms: int) -> dict:
    # Extract the exact 10 sliding-window features used during training in scripts/retrain.py
    demand = [r["demand"] for r in rows]
    last4 = demand[-4:]  # Most recent 4 weeks for short-term average and volatility
    last8 = demand[-8:]  # Most recent 8 weeks for medium-term baseline average
    next_date = datetime.fromtimestamp(next_week_ms / 1000, tz=timezone.utc)
    return {
        "lag_1": demand[-1],  # Demand 1 week ago
        "lag_2": demand[-2],  # Demand 2 weeks ago
        "lag_3": demand[-3],  # Demand 3 weeks ago
        "lag_4": demand[-4],  # Demand 4 weeks ago
        "rolling_mean_4": sum(last4) / len(last4),
        "rolling_std_4": statistics.stdev(last4),  # sample standard deviation (ddof=1), like pandas
        "rolling_mean_8": sum(last8) / len(last8),
        "month": next_date.month,  # Target week calendar month (1-12) for seasonality
        "week_of_year": iso_week(next_week_ms),  # Target week ISO week (1-53)
        "UnitPrice": rows[-1]["unit_price"],  # Latest known unit price
    }


def _tree_output(nodes: list, x: list) -> float:
    # Iterative binary-tree traversal over exported HistGradientBoostingRegressor JSON nodes
    node = nodes[0]
    while not node["leaf"]:
        value = x[node["f"]]  # Feature index stored in node["f"]
        # Route NaN values to miss_left; otherwise compare against numeric split threshold node["t"]
        go_left = node["miss_left"] if math.isnan(value) else value <= node["t"]
        node = nodes[node["l"] if go_left else node["r"]]
    return node["v"]


def predict_demand(model: dict, features: dict) -> float:
    # Align feature dict into the exact ordered vector expected by the exported trees
    x = [features[name] for name in model["features"]]
    total = model["baseline"]  # Start from model's initial intercept/baseline prediction
    for tree in model["trees"]:
        total += _tree_output(tree, x)  # Sum additive residual corrections from all 150 trees
    return total


def risk_label(current_stock: float, predicted: float) -> str:
    # Three-tier stockout risk threshold: <1.0x demand = HIGH, <1.5x = MEDIUM, >=1.5x = LOW
    if current_stock < predicted:
        return "HIGH RISK"
    if current_stock < 1.5 * predicted:
        return "MEDIUM RISK"
    return "LOW RISK"


def forecast_stockout(history: dict, model: dict, stock_code: str, current_stock: float) -> dict:
    """Returns {"ok": True, "data": {...}} or {"ok": False, "error": "..."}."""
    rows = history.get(stock_code)
    if not rows or len(rows) < MIN_HISTORY_WEEKS:
        return {"ok": False, "error": "Not enough history for this product code."}

    next_week = rows[-1]["week"] + 7 * DAY_MS  # Target prediction week is 7 days after last history week
    features = build_features(rows, next_week)
    predicted = max(predict_demand(model, features), 0)  # Clamp negative tree sums to 0 units
    rounded = math.floor(predicted * 10 + 0.5) / 10  # same rounding as JavaScript Math.round

    return {
        "ok": True,
        "data": {
            "stock_code": stock_code,
            "next_week": ms_to_date(next_week),
            "predicted_demand": rounded,
            "current_stock": current_stock,
            "risk": risk_label(current_stock, predicted),
        },
    }
