"""Next-week forecasts for every product, kept in memory for a few minutes.

Purpose: Computes next-week demand for all 3,803 products (with mean fallback for cold-start SKUs < 8 weeks) and caches the sorted list for 300 seconds.
Where used: Imported by `app.main` (`GET /forecasts`, `GET /stock/bulk`, `POST /predict`, and registered as a finish hook on `app.jobs`).
Workflow role: Powers the Dashboard KPIs and Top-50 table while automatically invalidating its cache whenever an upload or delete finishes.
"""
import threading
import time

from . import store
from .forecast import DAY_MS, forecast_stockout, ms_to_date
from .stock import MockStockProvider

TTL_SECONDS = 300  # Cache all-product forecasts for 5 minutes to avoid recomputing 3,803 SKUs per request
_cache = None  # Tuple of (monotonic_timestamp, forecast_list)
_lock = threading.Lock()  # Protects cache reads/writes across concurrent FastAPI worker threads


def _baseline_forecast(code: str, name, rows: list) -> dict:
    """Fallback forecast for newly added cold-start products with fewer than 8 weeks of history."""
    avg = sum(r["demand"] for r in rows) / len(rows)
    rounded = round(max(avg, 0.0), 1)
    next_week = ms_to_date(rows[-1]["week"] + 7 * DAY_MS)  # Advance 7 days past the latest recorded week
    return {
        "code": code,
        "name": name,
        "predicted_demand": rounded,
        "next_week": next_week,
        "baseline": True,  # Signals UI/API that this SKU used mean fallback instead of ML trees
    }


def compute() -> list:
    model = store.get_model()
    history = store.get_all_history()
    names = store.get_all_product_names()
    result = []
    for code, rows in history.items():
        # Reuse single-SKU inference helper; stock=0 because dashboard merges live stock separately
        r = forecast_stockout({code: rows}, model, code, 0)
        if r["ok"]:
            result.append({
                "code": code,
                "name": names.get(code),
                "predicted_demand": r["data"]["predicted_demand"],
                "next_week": r["data"]["next_week"],
            })
        elif rows:
            # Cold-start product (< 8 weeks): fall back to historical mean instead of dropping SKU
            result.append(_baseline_forecast(code, names.get(code), rows))
    result.sort(key=lambda f: f["predicted_demand"], reverse=True)  # Highest-demand SKUs appear first
    return result


def all_forecasts(provider=None) -> list:
    global _cache
    with _lock:
        if _cache and time.monotonic() - _cache[0] < TTL_SECONDS:
            items = _cache[1]
        else:
            items = compute()
            _cache = (time.monotonic(), items)  # Use monotonic clock so system clock jumps don't break TTL
    if provider is not None and isinstance(provider, MockStockProvider):
        provider.set_forecasts(items)  # the demo stock generator needs the forecasts
    return items


def reset() -> None:
    global _cache
    with _lock:
        _cache = None
