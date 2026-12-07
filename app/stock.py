"""Stock levels: a demo generator ("mock") or a warehouse system over HTTP ("rest").
The mock output matches the earlier JavaScript version exactly.

Purpose: Abstracts inventory retrieval behind `MockStockProvider` (deterministic seeded stock) and `RestStockProvider` (live WMS HTTP client with TTL cache).
Where used: Instantiated in `app.main` (`create_provider()`), passed to `app.forecasts.all_forecasts()`, and tested in `tests/test_products_and_stock.py`.
Workflow role: Supplies current stock-on-hand to `/forecasts`, `/stock/bulk`, `/stock/{product}`, and `/predict` (when manual stock is omitted).
"""
import math
import threading
import time

from .config import env

DEFAULT_TIMEOUT_S = 5.0
DEFAULT_CACHE_TTL_S = 60.0


def _wrap32(value: int) -> int:
    """Wrap an integer to 32 bits, like JavaScript's |0."""
    # Python integers have arbitrary precision; mask to 32-bit signed two's complement
    value &= 0xFFFFFFFF
    return value - 0x100000000 if value & 0x80000000 else value


def js_string_hash(text: str) -> int:
    """Same arithmetic as the earlier JavaScript hash: hash = ((hash << 5) - hash) + char, then |0."""
    # Reproduces JS djb2-style hash so mock stock levels remain identical across JS and Python
    h = 0
    for ch in text:
        h = _wrap32(_wrap32(h << 5) - h + ord(ch))
    return h


class MockStockProvider:
    provider = "mock"

    def __init__(self, forecasts=None):
        self.forecast_map = {}
        self.set_forecasts(forecasts or [])

    def set_forecasts(self, forecasts: list) -> None:
        self.forecast_map = {f["code"]: f["predicted_demand"] for f in forecasts}

    def _generate(self, code: str, forecast: float) -> int:
        if not forecast or forecast <= 0:
            return 0
        # Deterministic pseudo-random seed in [0, 1) derived from product code hash
        seeded = math.fmod(abs(math.sin(js_string_hash(code)) * 10000), 1000) / 1000  # 0 to 1
        # About 15% HIGH risk (<1.0x), 25% MEDIUM risk (1.0–1.5x), 60% LOW risk (1.5–2.5x)
        if seeded < 0.15:
            multiplier = 0.3 + seeded * 0.7
        elif seeded < 0.40:
            multiplier = 1.0 + (seeded - 0.15) / 0.25 * 0.5
        else:
            multiplier = 1.5 + (seeded - 0.40) / 0.60 * 1.0
        return int(math.floor(forecast * multiplier + 0.5))

    def get_stock_levels(self, codes) -> dict:
        return {code: self._generate(code, self.forecast_map.get(code, 0)) for code in codes}

    def get_stock_level(self, code: str) -> int:
        return self._generate(code, self.forecast_map.get(code, 0))

    def health_check(self) -> dict:
        return {"ok": True, "latencyMs": 1, "provider": "mock"}


class _Cache:
    """Thread-safe in-memory TTL cache for REST stock responses."""

    def __init__(self, ttl_s: float):
        self.ttl_s = ttl_s
        self.items: dict = {}  # Maps cache key -> (value, monotonic_expiry_timestamp)
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            entry = self.items.get(key)
            if entry is None:
                return None
            value, expires = entry
            if time.monotonic() > expires:  # Evict expired entries lazily on read
                del self.items[key]
                return None
            return value

    def set(self, key, value):
        with self.lock:
            self.items[key] = (value, time.monotonic() + self.ttl_s)

    def clear(self):
        with self.lock:
            self.items.clear()


class RestStockProvider:
    """Fetches live inventory levels from an external Warehouse Management System (WMS) over HTTP."""
    provider = "rest"

    def __init__(self):
        self.base_url = env("WMS_BASE_URL").rstrip("/")  # Strip trailing slash so endpoint joins are clean
        self.api_key = env("WMS_API_KEY")
        self.timeout = float(env("WMS_TIMEOUT_MS", "5000") or 5000) / 1000 or DEFAULT_TIMEOUT_S
        self.cache = _Cache(float(env("WMS_CACHE_TTL_MS", "60000") or 60000) / 1000 or DEFAULT_CACHE_TTL_S)

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"  # Attach Bearer token when WMS_API_KEY is set
        return headers

    def _client(self):
        import httpx  # imported here so the mock provider works without httpx
        return httpx.Client(timeout=self.timeout)

    def _require_url(self):
        if not self.base_url:
            raise RuntimeError("WMS_BASE_URL not configured")

    def get_stock_levels(self, codes) -> dict:
        self._require_url()
        codes = sorted(codes)  # Sort codes so identical sets hit the same cache key
        key = "bulk:" + ",".join(codes)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        with self._client() as client:
            response = client.post(f"{self.base_url}/stock/bulk", headers=self._headers(), json={"codes": codes})
        if response.status_code >= 400:
            raise RuntimeError(f"WMS API error: {response.status_code} {response.text[:200]}")
        data = response.json()
        result = {}
        # Support both {"stock": {"CODE": qty}} dict payloads and [{"code": ..., "qty": ...}] list payloads
        if isinstance(data.get("stock"), dict):
            for code, qty in data["stock"].items():
                result[code.upper()] = float(qty or 0)
        elif isinstance(data, list):
            for item in data:
                if item.get("code") and isinstance(item.get("qty"), (int, float)):
                    result[item["code"].upper()] = item["qty"]
        self.cache.set(key, result)
        return result

    def get_stock_level(self, code: str) -> float:
        self._require_url()
        key = f"single:{code.upper()}"
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        with self._client() as client:
            response = client.get(f"{self.base_url}/stock/{code.upper()}", headers=self._headers())
        if response.status_code == 404:  # Unknown SKU in WMS is treated as 0 stock on hand
            return 0
        if response.status_code >= 400:
            raise RuntimeError(f"WMS API error: {response.status_code} {response.text[:200]}")
        data = response.json()
        qty = 0
        # Check common WMS quantity field names in priority order
        for field in ("qty", "stock", "quantity"):
            if isinstance(data.get(field), (int, float)):
                qty = data[field]
                break
        self.cache.set(key, qty)
        return qty

    def health_check(self) -> dict:
        if not self.base_url:
            return {"ok": False, "error": "WMS_BASE_URL not configured", "provider": "rest"}
        start = time.monotonic()
        try:
            with self._client() as client:
                response = client.get(f"{self.base_url}/health", headers=self._headers())
            return {"ok": response.status_code < 400, "latencyMs": int((time.monotonic() - start) * 1000),
                    "provider": "rest", "status": response.status_code}
        except Exception as exc:  # network errors are reported, not raised
            return {"ok": False, "error": str(exc), "latencyMs": int((time.monotonic() - start) * 1000), "provider": "rest"}


def create_provider(forecasts=None):
    # Factory: selects "mock" (default deterministic demo) or "rest" (live WMS) from STOCK_PROVIDER
    kind = (env("STOCK_PROVIDER", "mock") or "mock").lower()
    if kind == "rest":
        return RestStockProvider()
    if kind == "database":
        raise RuntimeError('Database provider not yet implemented. Use "mock" or "rest".')
    return MockStockProvider(forecasts)
