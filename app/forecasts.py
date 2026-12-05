"""Next-week forecasts for every product, kept in memory for a few minutes."""
import threading
import time

from . import store
from .forecast import DAY_MS, forecast_stockout, ms_to_date
from .stock import MockStockProvider

TTL_SECONDS = 300
_cache = None  # (time, list)
_lock = threading.Lock()


def _baseline_forecast(code: str, name, rows: list) -> dict:
    """Fallback forecast for newly added cold-start products with fewer than 8 weeks of history."""
    avg = sum(r["demand"] for r in rows) / len(rows)
    rounded = round(max(avg, 0.0), 1)
    next_week = ms_to_date(rows[-1]["week"] + 7 * DAY_MS)
    return {
        "code": code,
        "name": name,
        "predicted_demand": rounded,
        "next_week": next_week,
        "baseline": True,
    }


def compute() -> list:
    model = store.get_model()
    history = store.get_all_history()
    names = store.get_all_product_names()
    result = []
    for code, rows in history.items():
        r = forecast_stockout({code: rows}, model, code, 0)
        if r["ok"]:
            result.append({
                "code": code,
                "name": names.get(code),
                "predicted_demand": r["data"]["predicted_demand"],
                "next_week": r["data"]["next_week"],
            })
        elif rows:
            result.append(_baseline_forecast(code, names.get(code), rows))
    result.sort(key=lambda f: f["predicted_demand"], reverse=True)
    return result


def all_forecasts(provider=None) -> list:
    global _cache
    with _lock:
        if _cache and time.monotonic() - _cache[0] < TTL_SECONDS:
            items = _cache[1]
        else:
            items = compute()
            _cache = (time.monotonic(), items)
    if provider is not None and isinstance(provider, MockStockProvider):
        provider.set_forecasts(items)  # the demo stock generator needs the forecasts
    return items


def reset() -> None:
    global _cache
    with _lock:
        _cache = None
