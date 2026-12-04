# Stockout Risk Predictor (FastAPI version)

A web app that forecasts next week's demand for each product and flags stockout risk.
It runs on FastAPI (Python), stores everything in MySQL, and serves the dashboard from `public/`.

## What's inside

| Path | Purpose |
|---|---|
| `app/main.py` | The FastAPI server: every web address the dashboard uses |
| `app/forecast.py`, `app/products.py`, `app/stock.py` | Forecast, product search and stock calculations (standard library only) |
| `app/store.py`, `app/db.py` | MySQL reads and writes |
| `app/training.py`, `app/jobs.py` | Add data (upload) and Delete, which retrain the model in the background |
| `app/gemini.py` | AI explanations (optional) |
| `scripts/seed.py` | Quick start: loads the files in `data/` into MySQL |
| `scripts/retrain.py` | Feature and model settings shared with the training code |
| `schema.sql` | Database tables (created automatically on start) |
| `public/` | The dashboard |
| `tests/` | Automated checks |

## Run it on your computer

1. Install Python 3.11 or newer.
2. Create the settings file: copy `.env.example` to `.env` and fill in the MySQL values.
3. Install the packages:
   ```
   python -m pip install -r requirements.txt
   ```
4. Load the data (one of these):
   - Quick start: `python scripts/seed.py`
   - Full history: start the server and use **Add data** to upload the Excel file.
5. Start the server:
   ```
   python -m uvicorn app.main:app --port 3000
   ```
6. Open http://localhost:3000. Interactive API docs are at http://localhost:3000/docs.

## Run the checks

```
python -m pip install -r requirements-dev.txt
python -m pytest
```
The database tests run only when `MYSQL_HOST` is set in `.env`.

## Main features

- **Predict:** type a product name or code, optionally enter the current stock, and click Predict.
- **Add data:** upload a file with the Online Retail columns. New rows are added, duplicate rows are skipped, and the model is retrained.
- **Delete product:** removes a product and its sales history from the database and retrains the model. The product no longer appears in search or on the dashboard. Deleting cannot be undone.

## Web addresses

| Method | Address | What it does |
|---|---|---|
| GET | `/products?q=` | Product search |
| POST | `/predict` | Forecast and risk for one product |
| GET | `/forecasts` | Forecast for every product |
| GET | `/history/{product}` | Past weeks and forecast for one product |
| GET | `/metrics` | Model accuracy and data summary |
| GET | `/health` | Server and database status |
| GET | `/stock/bulk`, `/stock/{product}`, `/stock/health` | Stock levels |
| POST | `/explain`, GET `/gemini/health` | AI explanation |
| GET | `/user-history` | Saved predictions |
| POST | `/upload` | Start an upload (base64 file) |
| GET | `/upload/status` | Progress of the current upload or delete |
| DELETE | `/products/{product}` | Delete a product |
