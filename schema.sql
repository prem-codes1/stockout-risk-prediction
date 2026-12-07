-- MySQL tables for the Stockout Risk Predictor.
-- Purpose: Defines the 10-table InnoDB schema (`products`, `product_words`, `weekly_sales`, `transactions`,
--          `model`, `metrics`, `user_history`, `uploads`, `app_state`, `sales_lines`).
-- Where used: Executed automatically by `app.db.apply_schema()` on FastAPI startup and in `scripts/seed.py`.
-- Workflow role: Establishes persistent storage, search indexes, and composite deduplication keys for the entire platform.
-- The app runs this file automatically when it connects, and creates only missing tables.
-- You can also run it by hand:  mysql -u USER -p DATABASE < schema.sql

CREATE TABLE IF NOT EXISTS products (
  code        VARCHAR(20)  NOT NULL PRIMARY KEY,
  name        VARCHAR(255) NOT NULL DEFAULT '',
  lower_code  VARCHAR(20)  NOT NULL,       -- Pre-lowercased for case-insensitive LIKE prefix queries
  lower_name  VARCHAR(255) NOT NULL DEFAULT '',
  INDEX idx_lower_name (lower_name),
  INDEX idx_lower_code (lower_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS product_words (
  code  VARCHAR(20)  NOT NULL,
  word  VARCHAR(255) NOT NULL,             -- Individual alphanumeric token for multi-word autocomplete
  INDEX idx_word (word),
  INDEX idx_code (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS weekly_sales (
  stock_code  VARCHAR(20) NOT NULL,
  week        DATETIME    NOT NULL,
  demand      DOUBLE      NOT NULL,
  unit_price  DOUBLE      NOT NULL,
  PRIMARY KEY (stock_code, week)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS transactions (
  id           CHAR(40)     NOT NULL PRIMARY KEY,
  stock_code   VARCHAR(20)  NOT NULL,
  description  VARCHAR(512) NOT NULL DEFAULT '',
  quantity     DOUBLE       NOT NULL,
  unit_price   DOUBLE       NOT NULL,
  week         DATETIME     NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS model (
  id        TINYINT NOT NULL PRIMARY KEY,  -- Singleton row (id=1) holding active production trees
  features  JSON    NOT NULL,              -- Ordered list of 10 feature names expected by trees
  baseline  DOUBLE  NOT NULL,              -- HistGradientBoosting initial intercept value
  trees     JSON    NOT NULL               -- Serialized 150 decision trees for pure-Python inference
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS metrics (
  id    TINYINT NOT NULL PRIMARY KEY,
  data  JSON    NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS user_history (
  id               BIGINT AUTO_INCREMENT PRIMARY KEY,
  product_input    VARCHAR(255),
  product_code     VARCHAR(20)  NOT NULL,
  product_name     VARCHAR(255),
  input_stock      DOUBLE NULL,
  stock_used       DOUBLE NOT NULL,
  stock_source     VARCHAR(20) NOT NULL,
  predicted_demand DOUBLE NOT NULL,
  next_week        DATE NOT NULL,
  risk             VARCHAR(20) NOT NULL,
  created_at       DATETIME NOT NULL,
  INDEX idx_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS uploads (
  id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
  file_name          VARCHAR(255),
  rows_in_file       INT,
  rows_added         INT,
  duplicates_skipped INT,
  new_products       INT,
  total_products     INT,
  mae_model          DOUBLE,
  created_at         DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS app_state (
  k  VARCHAR(50)  NOT NULL PRIMARY KEY,
  v  VARCHAR(255) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS sales_lines (
  invoice_no   VARCHAR(20)  NOT NULL,
  stock_code   VARCHAR(20)  NOT NULL,
  invoice_date DATETIME     NOT NULL,
  description  VARCHAR(512) NOT NULL DEFAULT '',
  quantity     DOUBLE       NOT NULL,
  unit_price   DOUBLE       NOT NULL,
  customer_id  VARCHAR(20)  NULL,
  country      VARCHAR(100) NULL,
  week         DATETIME     NOT NULL,
  -- Composite PK deduplicates repeated uploads on (invoice, SKU, exact timestamp)
  PRIMARY KEY (invoice_no, stock_code, invoice_date),
  INDEX idx_sales_stock (stock_code),
  INDEX idx_sales_week (week)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

