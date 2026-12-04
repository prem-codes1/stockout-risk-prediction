"""AI explanations for a forecast, using the Gemini REST API (text only)."""
import json
import re
import threading
import time
from datetime import datetime, timezone

from .config import env

DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_RATE_LIMIT = 30  # requests per minute
API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class RateLimiter:
    """Token bucket: at most `per_minute` requests per minute."""

    def __init__(self, per_minute: int = DEFAULT_RATE_LIMIT):
        self.capacity = float(per_minute)
        self.tokens = float(per_minute)
        self.refill_per_ms = float(per_minute) / 60000
        self.last = time.monotonic() * 1000
        self.lock = threading.Lock()

    def _refill(self):
        now = time.monotonic() * 1000
        self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.refill_per_ms)
        self.last = now

    def try_consume(self) -> bool:
        with self.lock:
            self._refill()
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            return False

    def retry_after_ms(self) -> int:
        with self.lock:
            self._refill()
            if self.tokens >= 1:
                return 0
            return int((1 - self.tokens) / self.refill_per_ms + 0.999)


def build_explanation_prompt(data: dict) -> str:
    history = [w.get("demand", 0) for w in (data.get("history") or [])][-12:]
    history_text = ", ".join(str(h) for h in history)
    f = data["features"]
    trend = f["rolling_mean_4"] - f["rolling_mean_8"]
    trend_direction = "rising" if trend > 5 else "falling" if trend < -5 else "stable"
    cv = f["rolling_std_4"] / f["rolling_mean_4"] if f["rolling_mean_4"] > 0 else 0
    volatility = "high" if cv > 0.5 else "moderate" if cv > 0.25 else "low"
    return f"""You are a supply chain analyst. Explain this demand forecast in plain English for a warehouse manager.

PRODUCT: {data['productName']} ({data['code']})
FORECAST WEEK: {data['nextWeek']}
PREDICTED DEMAND: {data['predictedDemand']:.1f} units
CURRENT STOCK: {data['currentStock']} units
RISK LEVEL: {data['risk']}

KEY METRICS:
- Recent 4-week average: {f['rolling_mean_4']:.1f} units (trend: {trend_direction})
- 8-week baseline average: {f['rolling_mean_8']:.1f} units
- Demand volatility: {volatility} (4-week std dev: {f['rolling_std_4']:.1f})
- Last 4 weeks actual: {f['lag_4']}, {f['lag_3']}, {f['lag_2']}, {f['lag_1']}
- Current unit price: ${f['UnitPrice']:.2f}
- Seasonality: Month {f['month']}, ISO Week {f['week_of_year']}

RECENT HISTORY (12 weeks): {history_text} units

INSTRUCTIONS:
- Write 3-4 sentences maximum
- Focus on actionable insights: why this forecast, what to watch
- Avoid technical ML jargon (no "features", "model", "trees")
- Be specific about drivers (price, seasonality, trend, volatility)
- Mention risk context if stock is low

OUTPUT FORMAT (JSON only, no markdown):
{{
  "summary": "One-sentence executive summary of the forecast",
  "drivers": ["Specific driver 1", "Specific driver 2", "Specific driver 3"],
  "risks": ["Risk factor to monitor", "Another risk factor"],
  "confidence": "HIGH|MEDIUM|LOW"
}}"""


def fallback_explanation() -> dict:
    return {
        "summary": "AI explanation unavailable. Using statistical forecast based on recent trends.",
        "drivers": ["Recent sales history", "Seasonal patterns", "Price levels"],
        "risks": ["Forecast uncertainty", "Demand volatility"],
        "confidence": "MEDIUM",
    }


def parse_explanation_response(text: str) -> dict:
    """Pull the JSON out of the reply. Falls back to a generic explanation if it can't be read."""
    try:
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            raise ValueError("No JSON found in response")
        parsed = json.loads(match.group(0))
        for field in ("summary", "drivers", "risks", "confidence"):
            if not parsed.get(field):
                raise ValueError(f"Missing field: {field}")
        confidence = str(parsed["confidence"]).upper()
        parsed["confidence"] = confidence if confidence in ("HIGH", "MEDIUM", "LOW") else "MEDIUM"
        drivers = parsed["drivers"] if isinstance(parsed["drivers"], list) else []
        risks = parsed["risks"] if isinstance(parsed["risks"], list) else []
        parsed["drivers"] = [str(d)[:150] for d in drivers[:3]]
        parsed["risks"] = [str(r)[:150] for r in risks[:3]]
        parsed["summary"] = str(parsed["summary"])[:300]
        return parsed
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"Failed to parse Gemini response: {exc}", flush=True)
        return fallback_explanation()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class GeminiService:
    def __init__(self):
        self.api_key = env("GEMINI_API_KEY")
        self.model_name = env("GEMINI_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL
        self.limiter = RateLimiter(int(env("GEMINI_RATE_LIMIT", str(DEFAULT_RATE_LIMIT)) or DEFAULT_RATE_LIMIT))

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _call(self, prompt: str) -> str:
        import httpx
        url = API_URL.format(model=self.model_name)
        with httpx.Client(timeout=30) as client:
            response = client.post(url, headers={"x-goog-api-key": self.api_key},
                                   json={"contents": [{"parts": [{"text": prompt}]}]})
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}: {response.text[:200]}")
        body = response.json()
        return body["candidates"][0]["content"]["parts"][0]["text"]

    def generate_explanation(self, data: dict) -> dict:
        if not self.is_configured():
            return {**fallback_explanation(), "generatedAt": _now(), "source": "fallback",
                    "note": "GEMINI_API_KEY not configured"}
        if not self.limiter.try_consume():
            retry = self.limiter.retry_after_ms()
            return {**fallback_explanation(), "generatedAt": _now(), "source": "rate_limited",
                    "note": f"Rate limited. Retry after {-(-retry // 1000)}s", "retryAfterMs": retry}
        try:
            explanation = parse_explanation_response(self._call(build_explanation_prompt(data)))
            return {**explanation, "generatedAt": _now(), "source": "gemini", "model": self.model_name}
        except Exception as exc:
            print(f"Gemini API error: {exc}", flush=True)
            return {**fallback_explanation(), "generatedAt": _now(), "source": "error",
                    "note": f"API error: {exc}"}

    def health_check(self) -> dict:
        if not self.is_configured():
            return {"ok": False, "configured": False, "error": "GEMINI_API_KEY not set"}
        try:
            self._call('Reply "ok"')
            return {"ok": True, "configured": True, "model": self.model_name, "latencyMs": 0}
        except Exception as exc:
            return {"ok": False, "configured": True, "error": str(exc)}


_service = None


def get_gemini() -> GeminiService:
    global _service
    if _service is None:
        _service = GeminiService()
    return _service
