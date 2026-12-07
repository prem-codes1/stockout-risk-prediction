"""Search, product resolution, mock stock and AI-reply parsing. No database needed.

Purpose: Unit-tests two-tier product search (`app.products`), JS-compatible hashing & deterministic stock (`app.stock`), and Gemini JSON/fallback parsing (`app.gemini`).
Where used: Executed by pytest (`python -m pytest`) without requiring MySQL or external APIs.
Workflow role: Regression suite protecting search ranking, mock stock determinism, and AI response resilience.
"""
from app.gemini import parse_explanation_response
from app.products import build_index, resolve_product, search_products
from app.stock import MockStockProvider, js_string_hash

PRODUCTS = [
    {"code": "85123A", "name": "WHITE HANGING HEART T-LIGHT HOLDER"},
    {"code": "22086", "name": "PAPER CHAIN KIT 50'S CHRISTMAS"},
    {"code": "22197", "name": "POPCORN HOLDER"},
]
INDEX = build_index(PRODUCTS)


def test_search_by_start_of_name():
    assert [p["code"] for p in search_products(INDEX, "wh")] == ["85123A"]


def test_search_by_words_in_name():
    assert [p["code"] for p in search_products(INDEX, "hanging heart")] == ["85123A"]


def test_resolve_by_code_any_case_and_exact_name():
    assert resolve_product(INDEX, {"85123A"}, "85123a") == {"status": "found", "code": "85123A"}
    assert resolve_product(INDEX, set(), "popcorn holder") == {"status": "found", "code": "22197"}


def test_unknown_text_is_not_found():
    assert resolve_product(INDEX, set(), "zzz") == {"status": "not_found"}


def test_js_hash_matches_the_old_javascript_version():
    assert js_string_hash("ab") == 3105  # ((97 * 31) + 98)


def test_mock_stock_is_deterministic_and_zero_without_forecast():
    mock = MockStockProvider([{"code": "X", "predicted_demand": 10}])
    assert mock.get_stock_level("X") == mock.get_stock_level("X")
    assert mock.get_stock_level("NO_FORECAST") == 0


def test_ai_reply_without_json_uses_fallback():
    assert parse_explanation_response("no json here")["confidence"] == "MEDIUM"


def test_ai_reply_with_json_is_read():
    text = '{"summary": "s", "drivers": ["a"], "risks": ["b"], "confidence": "high"}'
    assert parse_explanation_response(text)["confidence"] == "HIGH"
