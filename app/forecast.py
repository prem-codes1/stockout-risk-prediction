"""Next-week forecast and stockout risk. Standard library only.

Python port of the earlier JavaScript forecast. It produces the same numbers as the
original scikit-learn model (checked against tests/fixtures.json).
"""
import csv
import json
import math
import statistics
from datetime import datetime, timezone

DAY_MS = 24 * 60 * 60 * 1000
MIN_HISTORY_WEEKS = 8


def parse_date_ms(text: str) -> int:
    day = datetime.strptime(text.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(day.timestamp() * 1000)


def ms_to_date(ms: int) -> str:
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
    for rows in by_code.values():
        rows.sort(key=lambda r: r["week"])
    return by_code


def load_model_json(path) -> dict:
    with open(path, encoding="utf-8") as f:
        model = json.load(f)
    return {"features": model["features"], "baseline": model["baseline"], "trees": model["trees"]}


def iso_week(ms: int) -> int:
    """ISO week number (same as pandas' isocalendar().week)."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isocalendar()[1]


def build_features(rows: list, next_week_ms: int) -> dict:
    demand = [r["demand"] for r in rows]
    last4 = demand[-4:]
    last8 = demand[-8:]
    next_date = datetime.fromtimestamp(next_week_ms / 1000, tz=timezone.utc)
    return {
        "lag_1": demand[-1],
        "lag_2": demand[-2],
        "lag_3": demand[-3],
        "lag_4": demand[-4],
        "rolling_mean_4": sum(last4) / len(last4),
        "rolling_std_4": statistics.stdev(last4),  # sample standard deviation, like pandas
        "rolling_mean_8": sum(last8) / len(last8),
        "month": next_date.month,
        "week_of_year": iso_week(next_week_ms),
        "UnitPrice": rows[-1]["unit_price"],
    }


def _tree_output(nodes: list, x: list) -> float:
    node = nodes[0]
    while not node["leaf"]:
        value = x[node["f"]]
        go_left = node["miss_left"] if math.isnan(value) else value <= node["t"]
        node = nodes[node["l"] if go_left else node["r"]]
    return node["v"]


def predict_demand(model: dict, features: dict) -> float:
    x = [features[name] for name in model["features"]]
    total = model["baseline"]
    for tree in model["trees"]:
        total += _tree_output(tree, x)
    return total


def risk_label(current_stock: float, predicted: float) -> str:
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

    next_week = rows[-1]["week"] + 7 * DAY_MS
    features = build_features(rows, next_week)
    predicted = max(predict_demand(model, features), 0)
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
