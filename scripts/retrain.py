"""
Rebuilds the project data from the raw Online Retail sheet and retrains the model.

Writes:
  data/weekly_history.csv   weekly demand and unit price for every product code
  data/products.json        product code -> product name (for the search box)
  data/model_trees.json     the trained model, used by the Node server

Usage (run from the project folder):
  pip install pandas openpyxl scikit-learn numpy joblib
  python scripts/retrain.py path/to/Online_Retail.xlsx
"""
# ==============================================================================
# 1. IMPORTS & GLOBAL CONFIGURATION
# ==============================================================================
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

# Define project root and target data directory paths
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

# Stock codes that are fees, postage, adjustments and samples, not products
NON_PRODUCT_CODES = {
    "AMAZONFEE", "B", "BANK CHARGES", "C2", "CRUK", "D", "DOT",
    "M", "m", "PADS", "POST", "S",
}

# Exact list of 10 input features expected by both the ML model and Node.js server
FEATURES = [
    "lag_1", "lag_2", "lag_3", "lag_4",
    "rolling_mean_4", "rolling_std_4", "rolling_mean_8",
    "month", "week_of_year", "UnitPrice",
]
MIN_HISTORY_WEEKS = 8  # the same rule the server uses
WINDOW_WEEKS = 104    # train on the latest 2 years (the original data is about 53 weeks, so it is unaffected)


# ==============================================================================
# 2. DATA CLEANING & PREPROCESSING HELPERS
# ==============================================================================
def is_product(code):
    # Filter out non-product fees/adjustments and gift voucher codes
    return code not in NON_PRODUCT_CODES and not code.startswith("gift_")


def load_sheet(xlsx_path):
    print("Reading the Excel sheet (this can take a minute)...")
    # Load raw Excel file while forcing StockCode to remain a string (preserves leading zeros/letters)
    df = pd.read_excel(xlsx_path, dtype={"StockCode": str})
    # Codes are case-insensitive in the sheet ("85123a" and "85123A" are the same product)
    df["StockCode"] = df["StockCode"].str.strip().str.upper()
    # Keep only valid retail products
    df = df[df["StockCode"].map(is_product)].copy()
    # Weeks start on Monday, the same as the original weekly history
    df["Week"] = df["InvoiceDate"].dt.to_period("W-SUN").dt.start_time
    return df


def build_names(df):
    """Most common product name per code. Only all-capital descriptions count
    as names (this skips things like 'ebay' and 'Manual')."""
    # Drop rows with missing descriptions and trim whitespace
    d = df.dropna(subset=["Description"]).copy()
    d["Description"] = d["Description"].str.strip()
    # Keep only non-empty, ALL-CAPS descriptions to filter out manual/junk notes
    d = d[(d["Description"] != "") & (d["Description"] == d["Description"].str.upper())]
    # Count occurrences of each (StockCode, Description) pair and pick the most frequent name per code
    counts = (d.groupby(["StockCode", "Description"]).size()
                .reset_index(name="n")
                .sort_values(["StockCode", "n"], ascending=[True, False])
                .drop_duplicates("StockCode"))
    # Return a lookup dictionary mapping StockCode -> Clean Product Name
    return dict(zip(counts["StockCode"], counts["Description"]))


def build_weekly_table(df):
    """One row per product per week, including weeks with no sales (demand 0)."""
    # Only real sales count: positive quantity and positive price (excludes returns/cancellations)
    sales = df[(df["Quantity"] > 0) & (df["UnitPrice"] > 0)]
    # Aggregate total weekly quantity sold and average unit price per product per week
    weekly = (sales.groupby(["StockCode", "Week"])
                   .agg(Demand=("Quantity", "sum"), UnitPrice=("UnitPrice", "mean"))
                   .reset_index())

    # Create a complete Cartesian grid of (every product x every Monday) so zero-sale weeks exist explicitly.
    # If new data has a large (>180 day) gap from historical data (e.g. 2026 rows added to 2010-2011),
    # preserve the historical dense grid and attach the new active weeks instead of dropping history.
    distinct_weeks = np.sort(weekly["Week"].unique())
    last_week = pd.Timestamp(distinct_weeks[-1])
    first_week = pd.Timestamp(distinct_weeks[0])
    if (last_week - first_week).days > WINDOW_WEEKS * 7:
        diffs = pd.Series(distinct_weeks).diff().dt.days.fillna(0)
        gap_positions = diffs[diffs > 180].index.tolist()
        split_idx = gap_positions[-1] if gap_positions else len(distinct_weeks)
        hist_weeks_raw = distinct_weeks[:split_idx]
        recent_weeks = pd.DatetimeIndex(distinct_weeks[split_idx:])
        if len(hist_weeks_raw) > 0:
            h_last = pd.Timestamp(hist_weeks_raw[-1])
            h_first = max(pd.Timestamp(hist_weeks_raw[0]), h_last - pd.Timedelta(weeks=WINDOW_WEEKS - 1))
            weeks = pd.date_range(h_first, h_last, freq="W-MON").union(recent_weeks)
        else:
            weeks = recent_weeks
    else:
        first_in_win = max(first_week, last_week - pd.Timedelta(weeks=WINDOW_WEEKS - 1))
        weeks = pd.date_range(first_in_win, last_week, freq="W-MON")
    codes = sorted(weekly["StockCode"].unique())
    grid = pd.MultiIndex.from_product([codes, weeks], names=["StockCode", "Week"]).to_frame(index=False)

    # Merge actual weekly sales onto the complete grid and fill missing weeks with 0 demand
    table = grid.merge(weekly, on=["StockCode", "Week"], how="left")
    table["Demand"] = table["Demand"].fillna(0.0)

    # Weeks with no sales keep the last known price (then the next known price)
    table = table.sort_values(["StockCode", "Week"])
    table["UnitPrice"] = table.groupby("StockCode")["UnitPrice"].transform(lambda s: s.ffill().bfill())
    return table.reset_index(drop=True)


# ==============================================================================
# 3. FEATURE ENGINEERING (SLIDING WINDOW)
# ==============================================================================
def make_training_rows(table):
    """Each row: features from the weeks BEFORE a target week, target = that week's demand.
    This matches how the server predicts: it only looks at past weeks."""
    rows = []
    # Process each product's time series independently
    for code, group in table.groupby("StockCode", sort=False):
        demand = group["Demand"].to_numpy()
        price = group["UnitPrice"].to_numpy()
        weeks = group["Week"].to_numpy()

        # Slide an 8-week lookback window forward one week at a time
        for t in range(MIN_HISTORY_WEEKS, len(demand)):
            past = demand[t - MIN_HISTORY_WEEKS:t]  # Previous 8 weeks of demand
            target_week = pd.Timestamp(weeks[t])    # The target week we want to predict

            # Build the feature dictionary strictly from past weeks (no data leakage)
            rows.append({
                "StockCode": code,
                "Week": target_week,
                "lag_1": past[-1], "lag_2": past[-2], "lag_3": past[-3], "lag_4": past[-4],
                "rolling_mean_4": past[-4:].mean(),          # Average demand over last 4 weeks
                "rolling_std_4": past[-4:].std(ddof=1),      # Demand volatility over last 4 weeks
                "rolling_mean_8": past.mean(),               # Average demand over last 8 weeks
                "month": target_week.month,                  # Calendar month seasonality
                "week_of_year": int(target_week.isocalendar().week),  # ISO week seasonality
                "UnitPrice": price[t - 1],                   # Most recent known unit price
                "Demand": demand[t],                         # Ground-truth target demand
            })
    return pd.DataFrame(rows)


# ==============================================================================
# 4. MODEL DEFINITION & JSON EXPORT FOR NODE.JS
# ==============================================================================
def export_model(model, path):
    # Extract internal decision tree nodes from scikit-learn's HistGradientBoostingRegressor
    trees = []
    for predictors in model._predictors:
        trees.append([
            {
                "leaf": bool(n["is_leaf"]),               # True if terminal leaf node, False if split node
                "v": float(n["value"]),                   # Prediction value (used if leaf=True)
                "f": int(n["feature_idx"]),               # Index of feature to split on (in FEATURES list)
                "t": float(n["num_threshold"]),           # Numeric split threshold
                "miss_left": bool(n["missing_go_to_left"]), # Branch direction if feature value is NaN
                "l": int(n["left"]),                      # Child node index when value <= threshold
                "r": int(n["right"]),                     # Child node index when value > threshold
            }
            for n in predictors[0].nodes
        ])

    # Package feature names, initial baseline prediction, and all trees into a compact JSON payload
    out = {
        "features": FEATURES,
        "baseline": float(model._baseline_prediction[0][0]),
        "trees": trees,
    }
    # [FILE 4 WRITTEN HERE] Writes data/model_trees.json
    path.write_text(json.dumps(out, separators=(",", ":")))


def new_model():
    # Same tree settings as the original model. The loss is absolute error,
    # which matches the MAE we measure (it scored better than squared error on the test weeks).
    return HistGradientBoostingRegressor(loss="absolute_error", learning_rate=0.05,
                                         max_depth=5, max_iter=150, random_state=42)


# ==============================================================================
# 5. MAIN EXECUTION PIPELINE
# ==============================================================================
def main():
    # Ensure the user passed the path to the raw Excel dataset
    if len(sys.argv) < 2:
        sys.exit("Usage: python scripts/retrain.py path/to/Online_Retail.xlsx")

    # Step 1: Load raw Excel data, clean product names, and build complete weekly demand table
    df = load_sheet(sys.argv[1])
    names = build_names(df)
    table = build_weekly_table(df)
    print(f"Products: {table['StockCode'].nunique()}  (with names: {sum(c in names for c in table['StockCode'].unique())})")
    print(f"Weeks: {table['Week'].nunique()}  Rows: {len(table)}")

    # Step 2: Save weekly_history.csv and products.json to the data/ folder
    DATA.mkdir(exist_ok=True)
    out = table.copy()
    out["Week"] = out["Week"].dt.strftime("%Y-%m-%d")
    # [FILE 1 WRITTEN HERE] Writes data/weekly_history.csv
    out.to_csv(DATA / "weekly_history.csv", index=False, float_format="%.10g")
    products = [{"code": c, "name": names[c]} for c in sorted(names) if c in set(table["StockCode"])]
    # [FILE 2 WRITTEN HERE] Writes data/products.json
    (DATA / "products.json").write_text(json.dumps({"products": products}, ensure_ascii=False, indent=1))
    print(f"Wrote data/weekly_history.csv and data/products.json ({len(products)} named products)")

    # Step 3: Build sliding-window rows and split out the last 8 weeks for out-of-time validation
    train_rows = make_training_rows(table)
    cutoff = sorted(train_rows["Week"].unique())[-8]
    train = train_rows[train_rows["Week"] < cutoff]
    test = train_rows[train_rows["Week"] >= cutoff]
    print(f"Training rows: {len(train)}   Test rows (last 8 weeks): {len(test)}")

    # Step 4: Train validation model, compute MAE vs. 4-week rolling average, and save metrics.json
    model = new_model().fit(train[FEATURES], train["Demand"])
    pred = np.maximum(model.predict(test[FEATURES]), 0)  # Clip any negative predictions to 0
    mae = np.mean(np.abs(pred - test["Demand"]))
    baseline_mae = np.mean(np.abs(test["rolling_mean_4"] - test["Demand"]))
    print(f"Test MAE, model: {mae:.2f} units   simple 4-week average: {baseline_mae:.2f} units")
    metrics = {
        "mae_model": round(float(mae), 2),
        "mae_4week_average": round(float(baseline_mae), 2),
        "test_weeks": 8,
        "data_from": table["Week"].min().strftime("%Y-%m-%d"),
        "data_to": table["Week"].max().strftime("%Y-%m-%d"),
        "products": int(table["StockCode"].nunique()),
        "products_named": len(products),
        "trained_on": pd.Timestamp.now().strftime("%Y-%m-%d"),
    }
    # [FILE 3 WRITTEN HERE] Writes data/metrics.json
    (DATA / "metrics.json").write_text(json.dumps(metrics, indent=2))

    # Step 5: Retrain final model on 100% of historical rows and export trees to model_trees.json
    final = new_model().fit(train_rows[FEATURES], train_rows["Demand"])
    # [CALLS FILE 4 EXPORT] Calls export_model() to write data/model_trees.json
    export_model(final, DATA / "model_trees.json")
    print("Wrote data/model_trees.json")


if __name__ == "__main__":
    main()