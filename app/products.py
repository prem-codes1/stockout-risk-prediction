"""Product name and code search. Standard library only.

Purpose: Builds an in-memory lowercase/word-token index (`build_index`) and performs two-tier prefix/multi-word search (`search_products`) and disambiguation (`resolve_product`).
Where used: Imported by `app.store` (to rank SQL candidate rows) and `tests/test_products_and_stock.py`.
Workflow role: Powers real-time Product Search autocomplete (`GET /products?q=`) and resolves user-typed names/codes into exact SKUs for `/predict` and `DELETE /products/{product}`.
"""
import re

_WORD = re.compile(r"[^a-z0-9]+")  # Splits product names into alphanumeric search tokens


def build_index(products: list) -> list:
    """products: [{code, name}] -> index with lowercase text and word lists."""
    index = []
    for p in products:
        lower_name = (p["name"] or "").lower()
        index.append({
            "code": p["code"],
            "name": p["name"] or "",
            "lower_code": p["code"].lower(),
            "lower_name": lower_name,
            "words": [w for w in _WORD.split(lower_name) if w],  # Pre-tokenized words for fast prefix matching
        })
    return index


def search_products(index: list, text: str, limit: int = 10) -> list:
    """Names or codes that START with the text, or where every typed word starts a word in the name.
    Names that start with the text are listed first."""
    query = text.strip().lower()
    if not query:
        return []
    tokens = [t for t in _WORD.split(query) if t]
    start_matches, word_matches = [], []
    for p in index:
        if p["lower_name"].startswith(query) or p["lower_code"].startswith(query):
            start_matches.append(p)  # Tier 1: exact prefix match on full name or code
        elif tokens and all(any(w.startswith(t) for w in p["words"]) for t in tokens):
            word_matches.append(p)  # Tier 2: every typed token matches the start of at least one word
    return [{"code": p["code"], "name": p["name"]} for p in (start_matches + word_matches)[:limit]]


def resolve_product(index: list, history_codes: set, text: str) -> dict:
    """Turns typed text into one product code.
    Returns {"status": "found", "code"}, {"status": "ambiguous", "matches"} or {"status": "not_found"}."""
    typed = text.strip()
    if not typed:
        return {"status": "not_found"}

    # Try exact code match (as-typed and uppercase) before falling back to fuzzy name search
    for candidate in dict.fromkeys([typed, typed.upper()]):
        if candidate in history_codes:
            return {"status": "found", "code": candidate}

    lower = typed.lower()
    exact = [p for p in index if p["lower_name"] == lower]
    if len(exact) == 1:
        return {"status": "found", "code": exact[0]["code"]}
    if len(exact) > 1:
        return {"status": "ambiguous", "matches": [{"code": p["code"], "name": p["name"]} for p in exact]}

    matches = search_products(index, typed, 10)
    if len(matches) == 1:
        return {"status": "found", "code": matches[0]["code"]}
    if len(matches) > 1:
        return {"status": "ambiguous", "matches": matches}
    return {"status": "not_found"}
