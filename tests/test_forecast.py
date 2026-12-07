"""Checks the forecast against the original model's predictions (tests/fixtures.json). No database needed.

Purpose: Validates `load_history_csv`, ISO week calculation parity with pandas, and 496 model-parity fixture predictions in `app.forecast`.
Where used: Executed by pytest (`python -m pytest`) in CI and local development without requiring MySQL.
Workflow role: Guarantees the pure-Python JSON tree evaluator matches scikit-learn outputs within ±0.05 units.
"""
import json
from pathlib import Path

from app.forecast import forecast_stockout, iso_week, load_history_csv, load_model_json, parse_date_ms

ROOT = Path(__file__).resolve().parent.parent
HISTORY = load_history_csv(ROOT / "data" / "weekly_history.csv")
MODEL = load_model_json(ROOT / "data" / "model_trees.json")
FIXTURES = json.loads((Path(__file__).parent / "fixtures.json").read_text(encoding="utf-8"))


def test_history_loads_every_product():
    assert len(HISTORY) == 3803
    assert len(HISTORY["15036"]) == 54


def test_iso_week_numbers_match_pandas():
    cases = {"2010-01-03": 53, "2010-01-04": 1, "2011-12-12": 50, "2020-12-28": 53, "2021-01-04": 1}
    for date, week in cases.items():
        assert iso_week(parse_date_ms(date)) == week, date


def test_predictions_and_risk_match_the_original_model():
    for fx in FIXTURES:
        inp, exp = fx["input"], fx["expected"]
        result = forecast_stockout(HISTORY, MODEL, inp["stock_code"], inp["current_stock"])
        if exp.get("error"):
            assert result["ok"] is False and result["error"] == exp["error"]
            continue
        assert result["ok"], inp
        assert result["data"]["next_week"] == exp["next_week"], inp
        assert result["data"]["risk"] == exp["risk"], inp
        assert abs(result["data"]["predicted_demand"] - exp["predicted_demand"]) <= 0.05 + 1e-9, inp
