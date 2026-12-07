"""FastAPI server for the Stockout Risk Predictor.

Purpose: Defines all 16 HTTP REST endpoints, lifespan MySQL/model initialization, error handlers, chunked upload assembly, and static SPA serving.
Where used: Entrypoint launched by Uvicorn (`uvicorn app.main:app --port 3000`) locally and inside the Docker container on Render.
Workflow role: Central API orchestrator connecting the browser SPA (`public/`) to pure-Python inference (`forecast.py`), MySQL (`store.py`), stock (`stock.py`), Gemini AI (`gemini.py`), and background retraining (`jobs.py`, `training.py`).

Start it with:   python -m uvicorn app.main:app --port 3000
Open:            http://localhost:3000
Interactive API docs (for testing): http://localhost:3000/docs
"""
import base64
import binascii
import logging
import math
import os
import tempfile
import uuid
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError

from . import db, forecasts, jobs, store
from .config import PUBLIC_DIR
from .forecast import forecast_stockout
from .gemini import get_gemini
from .stock import MockStockProvider, create_provider

log = logging.getLogger("uvicorn.error")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
provider = create_provider()
jobs.add_finish_hook(forecasts.reset)  # new data means new forecasts


@asynccontextmanager
async def lifespan(app):
    # Runs once on server startup: ensures MySQL tables exist and preloads cached model trees
    db_ready = False
    try:
        db.apply_schema()
        db_ready = True
        log.info("Connected to MySQL")
    except Exception as exc:
        # Log but do not re-raise so Uvicorn still binds $PORT and passes/retries Render health checks
        log.error("Could not connect to MySQL on startup: %s", exc)
        log.error("Check the MYSQL_* settings; server will stay up and retry on incoming requests.")
    if db_ready:
        try:
            store.get_model()
            log.info("Trained model loaded")
        except Exception:
            log.warning("No trained model in the database yet. Run: python scripts/seed.py, "
                        "or upload data on the Add data page.")
    yield


app = FastAPI(title="Stockout Risk Predictor", lifespan=lifespan)


@app.exception_handler(SQLAlchemyError)
async def database_error(request, exc):
    # Return structured 503 JSON instead of raw stack traces when MySQL is unreachable
    return JSONResponse(status_code=503, content={
        "error": "Database not available. Check the MYSQL_* settings in .env.", "detail": str(exc)[:300]})


@app.exception_handler(db.DatabaseNotConfigured)
async def database_not_configured(request, exc):
    return JSONResponse(status_code=503, content={
        "error": "Database not available. Check the MYSQL_* settings in .env.", "detail": str(exc)})


@app.exception_handler(Exception)
async def unexpected_error(request, exc):
    log.error("Unexpected error: %s", exc)
    return JSONResponse(status_code=500, content={"error": str(exc) or "Something went wrong."})


def _prepare_stock() -> None:
    if isinstance(provider, MockStockProvider):
        forecasts.all_forecasts(provider)


def _number(value):
    if value is None or value == "":
        return float("nan")
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


# ---------- products and forecasts ----------

@app.get("/products")
def products(q: str = ""):
    return {"products": store.search_products_db(q, 10)}


@app.get("/forecasts")
def all_forecast_rows():
    items = forecasts.all_forecasts(provider)
    live = {}
    try:
        _prepare_stock()
        live = provider.get_stock_levels([f["code"] for f in items])
    except Exception as exc:
        log.warning("Failed to fetch live stock: %s", exc)
    enriched = [{**f, "live_stock": live.get(f["code"]), "stock_source": "live" if f["code"] in live else "none"}
                for f in items]
    return {"forecasts": enriched}


@app.get("/history/{product}")
def history(product: str):
    code = store.find_code(product)
    if not code:
        return JSONResponse(status_code=404, content={"error": f'No history for product "{product}".'})
    rows = store.get_history_rows(code)
    result = forecast_stockout({code: rows}, store.get_model(), code, 0)
    return {
        "code": code,
        "name": store.get_product_name(code),
        "weeks": [{"week": _date(r["week"]), "demand": r["demand"], "unit_price": r["unit_price"]} for r in rows],
        "forecast": ({"next_week": result["data"]["next_week"],
                      "predicted_demand": result["data"]["predicted_demand"]} if result["ok"] else None),
    }


def _date(ms: int) -> str:
    from .forecast import ms_to_date
    return ms_to_date(ms)


@app.get("/metrics")
def metrics():
    data = store.get_metrics()
    if not data:
        return JSONResponse(status_code=404, content={"error": "Metrics not found in database. Run: python scripts/seed.py"})
    return data


@app.get("/health")
def health():
    return {"status": "ok", "database": "connected", "products": store.count_products()}


# ---------- stock ----------

@app.get("/stock/health")
def stock_health():
    return provider.health_check()


@app.get("/stock/bulk")
def stock_bulk(codes: str = ""):
    try:
        if codes:
            wanted = [c.strip().upper() for c in codes.split(",") if c.strip()]
        else:
            wanted = [f["code"] for f in forecasts.all_forecasts(provider)]
        _prepare_stock()
        levels = provider.get_stock_levels(wanted)
        return {"stock": levels, "source": "live", "count": len(levels)}
    except Exception as exc:
        log.error("Bulk stock fetch error: %s", exc)
        return JSONResponse(status_code=502, content={"error": "Failed to fetch stock from provider", "detail": str(exc)})


@app.get("/stock/{product}")
def stock_one(product: str):
    code = store.find_code(product)
    if not code:
        return JSONResponse(status_code=404, content={"error": f"No such product: {product}"})
    try:
        _prepare_stock()
        return {"code": code, "stock": provider.get_stock_level(code), "source": "live"}
    except Exception as exc:
        log.error("Stock fetch error: %s", exc)
        return JSONResponse(status_code=502, content={"error": "Failed to fetch stock from provider", "detail": str(exc)})


# ---------- AI explanation ----------

@app.get("/gemini/health")
def gemini_health():
    return get_gemini().health_check()


@app.post("/explain")
def explain(body: dict = Body(default_factory=dict)):
    product = body.get("product")
    forecast = body.get("forecast") or {}
    features = body.get("features")
    history_rows = body.get("history")
    if not product:
        return JSONResponse(status_code=400, content={"error": "Missing required field: product"})
    if isinstance(product, dict):
        product = product.get("code") or product.get("stock_code") or product
    typed = str(product)
    resolved = store.resolve_product_db(typed)
    if resolved["status"] != "found":
        return JSONResponse(status_code=404, content={"error": f"Product not found: {typed}"})
    code = resolved["code"]

    if not history_rows:
        db_rows = store.get_history_rows(code)
        history_rows = [{"week": _date(r["week"]), "demand": r["demand"], "unit_price": r["unit_price"]} for r in db_rows]
    if not features and history_rows:
        recent = history_rows[-8:]
        d = [float(w.get("demand") or 0) for w in recent]
        last4 = d[-4:]
        mean4 = sum(last4) / max(len(last4), 1)
        std4 = (sum((x - mean4) ** 2 for x in last4) / max(len(last4) - 1, 1)) ** 0.5 if len(last4) > 1 else 0.0
        features = {
            "lag_1": d[-1] if len(d) >= 1 else 0,
            "lag_2": d[-2] if len(d) >= 2 else 0,
            "lag_3": d[-3] if len(d) >= 3 else 0,
            "lag_4": d[-4] if len(d) >= 4 else 0,
            "rolling_mean_4": mean4,
            "rolling_std_4": std4,
            "rolling_mean_8": sum(d) / max(len(d), 1),
            "UnitPrice": float(recent[-1].get("unit_price") or 0),
            "month": 12,
            "week_of_year": 49,
        }
    if not forecast or not features or not history_rows:
        return JSONResponse(status_code=400, content={"error": "Missing required fields: product, forecast, features, history"})

    predicted = float(forecast.get("predicted_demand") or 0)
    stock = float(forecast.get("current_stock") if forecast.get("current_stock") is not None else 0)
    metrics_doc = store.get_metrics() or {}
    typical_err = float(metrics_doc.get("mae_model") or 0)
    suggested_order = max(0, round(predicted + typical_err - stock))

    explanation = get_gemini().generate_explanation({
        "productName": store.get_product_name(code) or code,
        "code": code,
        "predictedDemand": predicted,
        "currentStock": stock,
        "risk": forecast.get("risk") or "UNKNOWN",
        "suggestedOrder": suggested_order,
        "features": features,
        "history": history_rows,
        "nextWeek": forecast.get("next_week") or "unknown",
    })
    return {"explanation": explanation}


# ---------- prediction for one product ----------

@app.post("/predict")
def predict(body: dict = Body(default_factory=dict)):
    raw_product = body.get("product") if body.get("product") is not None else body.get("stock_code")
    product_text = str(raw_product).strip() if isinstance(raw_product, (str, int, float)) and not isinstance(raw_product, bool) else ""
    raw_stock = body.get("current_stock")
    if isinstance(raw_stock, str):
        raw_stock = raw_stock.strip()
    has_explicit = raw_stock is not None and raw_stock != ""  # Distinguish omitted stock from explicit 0
    current = _number(raw_stock) if has_explicit else float("nan")
    stock_source = "manual"

    if not product_text:
        return JSONResponse(status_code=400, content={"error": "Please enter a product name or code."})
    resolved = store.resolve_product_db(product_text)
    if resolved["status"] == "not_found":
        return JSONResponse(status_code=404, content={"error": f'No product matches "{product_text}".'})
    if resolved["status"] == "ambiguous":
        return JSONResponse(status_code=409, content={"error": "More than one product matches. Please pick one.",
                                                      "matches": resolved["matches"]})
    code = resolved["code"]

    # If no valid manual stock was supplied, fall back to the configured live/mock stock provider
    if not has_explicit or not math.isfinite(current) or current < 0:
        try:
            _prepare_stock()
            current = float(provider.get_stock_level(code))
            if not math.isfinite(current):
                raise ValueError("the stock provider returned no value")
            stock_source = "live"
        except Exception as exc:
            log.warning("Failed to fetch live stock, defaulting to 0: %s", exc)
            current = 0.0
            stock_source = "fallback"

    rows = store.get_history_rows(code)
    result = forecast_stockout({code: rows} if rows else {}, store.get_model(), code, current)
    if not result["ok"]:
        return JSONResponse(status_code=404, content={"error": result["error"]})

    data = result["data"]
    name = store.get_product_name(code)
    try:
        store.save_user_prediction({
            "product_input": product_text,
            "product_code": code,
            "product_name": name,
            "input_stock": _number(raw_stock) if has_explicit else None,
            "stock_used": current,
            "stock_source": stock_source,
            "predicted_demand": data["predicted_demand"],
            "next_week": data["next_week"],
            "risk": data["risk"],
        })
    except Exception as exc:  # a failed save must not stop the forecast
        log.warning("Could not save prediction history: %s", exc)
    return {**data, "product_name": name, "stock_source": stock_source}


@app.get("/user-history")
def user_history(limit: int = 50):
    return {"history": store.list_user_predictions(limit)}


# ---------- add data and retrain ----------

@app.post("/upload", status_code=202)
def upload(body: dict = Body(default_factory=dict)):
    file_name = os.path.basename(str(body.get("file_name") or ""))
    ext = os.path.splitext(file_name)[1].lower()
    if ext not in (".xlsx", ".csv"):
        return JSONResponse(status_code=400, content={"error": "Please choose an .xlsx or .csv file."})
    try:
        data = base64.b64decode(body.get("data_base64") or "", validate=False)
    except (binascii.Error, ValueError):
        return JSONResponse(status_code=400, content={"error": "The file could not be read."})
    if not data:
        return JSONResponse(status_code=400, content={"error": "The file is empty."})
    if len(data) > MAX_UPLOAD_BYTES:
        return JSONResponse(status_code=413, content={"error": "The file is larger than 25 MB."})
    if jobs.is_running():
        return JSONResponse(status_code=409, content={
            "error": "Another upload update is in progress, please wait.",
            "busy": True,
            "job": jobs.status(),
        })

    from . import training  # loaded only when needed, so the rest of the server runs without pandas
    fd, path = tempfile.mkstemp(suffix=ext)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    jobs.start("upload", file_name, _upload_task, path, file_name)
    return {"status": "running"}


def _upload_task(path: str, file_name: str, progress):
    from . import training
    try:
        return training.run_upload(path, file_name, progress)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


_pending_uploads: dict = {}  # uploads being received in pieces


@app.post("/upload/start")
def upload_start(body: dict = Body(default_factory=dict)):
    file_name = os.path.basename(str(body.get("file_name") or ""))
    ext = os.path.splitext(file_name)[1].lower()
    if ext not in (".xlsx", ".csv"):
        return JSONResponse(status_code=400, content={"error": "Please choose an .xlsx or .csv file."})
    if jobs.is_running():
        return JSONResponse(status_code=409, content={
            "error": "Another upload update is in progress, please wait.",
            "busy": True,
            "job": jobs.status(),
        })
    fd, path = tempfile.mkstemp(suffix=ext)
    os.close(fd)
    upload_id = uuid.uuid4().hex
    _pending_uploads[upload_id] = {"path": path, "name": file_name, "next": 0, "size": 0}
    return {"upload_id": upload_id}


@app.post("/upload/chunk")
def upload_chunk(body: dict = Body(default_factory=dict)):
    pending = _pending_uploads.get(str(body.get("upload_id") or ""))
    if not pending:
        return JSONResponse(status_code=404, content={"error": "The upload was not found. Please start again."})
    # Enforce strict sequential chunk ordering so out-of-order packets cannot corrupt the temp file
    if int(body.get("index", -1)) != pending["next"]:
        return JSONResponse(status_code=409, content={"error": "The upload arrived out of order. Please start again."})
    try:
        data = base64.b64decode(body.get("data_base64") or "")
    except (binascii.Error, ValueError):
        return JSONResponse(status_code=400, content={"error": "A part of the file could not be read. Please start again."})
    pending["size"] += len(data)
    if pending["size"] > MAX_UPLOAD_BYTES:
        _pending_uploads.pop(str(body.get("upload_id")), None)
        os.remove(pending["path"])
        return JSONResponse(status_code=413, content={"error": "The file is larger than 25 MB."})
    with open(pending["path"], "ab") as f:  # Append decoded binary chunk to temp file
        f.write(data)
    pending["next"] += 1
    return {"received": pending["size"]}


@app.post("/upload/finish")
def upload_finish(body: dict = Body(default_factory=dict)):
    pending = _pending_uploads.pop(str(body.get("upload_id") or ""), None)
    if not pending:
        return JSONResponse(status_code=404, content={"error": "The upload was not found. Please start again."})
    if pending["size"] == 0:
        os.remove(pending["path"])
        return JSONResponse(status_code=400, content={"error": "The file is empty."})
    if jobs.is_running():
        os.remove(pending["path"])
        return JSONResponse(status_code=409, content={
            "error": "Another upload update is in progress, please wait.",
            "busy": True,
            "job": jobs.status(),
        })
    from . import training  # noqa: F401  (loaded when the job runs)
    jobs.start("upload", pending["name"], _upload_task, pending["path"], pending["name"])
    return JSONResponse(status_code=202, content={"status": "running"})


@app.get("/upload/status")
def upload_status():
    return jobs.status() if jobs.status().get("status") != "idle" else {"status": "idle"}


@app.delete("/products/{product}")
def delete_product(product: str):
    if jobs.is_running():
        return JSONResponse(status_code=409, content={"error": "An update is already running. Wait for it to finish, then try again."})
    from . import training
    if not training.original_loaded():
        return JSONResponse(status_code=409, content={"error": training.NOT_LOADED_MESSAGE})
    resolved = store.resolve_product_db(product)
    if resolved["status"] == "not_found":
        return JSONResponse(status_code=404, content={"error": f'No product matches "{product}".'})
    if resolved["status"] == "ambiguous":
        return JSONResponse(status_code=409, content={"error": "More than one product matches. Type the exact code.",
                                                      "matches": resolved["matches"]})
    code = resolved["code"]
    name = store.get_product_name(code)
    removed = store.delete_product(code)
    forecasts.reset()
    store.clear_model_cache()
    from . import training
    jobs.start("delete", code, training.run_retrain_after_delete, code, name)
    return {"deleted_code": code, "deleted_name": name, "sales_rows_removed": removed, "status": "retraining"}


@app.post("/admin/remove-data-after")
def remove_data_after(date: str):
    """Deletes every sales line dated after `date` (YYYY-MM-DD), then retrains the model.
    Use it to remove test rows that were added with later dates. Do not use it on real later data."""
    import re
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
        return JSONResponse(status_code=400, content={"error": "Use the date format YYYY-MM-DD, for example 2011-12-31."})
    if jobs.is_running():
        return JSONResponse(status_code=409, content={"error": "An update is already running. Wait for it to finish, then try again."})
    from . import training
    if not training.original_loaded():
        return JSONResponse(status_code=409, content={"error": training.NOT_LOADED_MESSAGE})
    removed = db.execute("DELETE FROM sales_lines WHERE week > :d", d=date + " 23:59:59")
    forecasts.reset()
    store.clear_model_cache()
    jobs.start("cleanup", date, training.run_rebuild)
    return {"sales_lines_removed": removed, "status": "rebuilding", "keep_data_up_to": date}


# Serve index.html for client-side History API routes so browser refreshes don't 404
@app.get("/dashboard", include_in_schema=False)
@app.get("/search", include_in_schema=False)
@app.get("/add-data", include_in_schema=False)
def spa_routes():
    return FileResponse(PUBLIC_DIR / "index.html")


# The web page (dashboard). Must be last so the API routes above are matched first.
app.mount("/", StaticFiles(directory=str(PUBLIC_DIR), html=True), name="public")
