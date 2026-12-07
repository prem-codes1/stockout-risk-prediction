"""Settings from the .env file (or the environment).

Purpose: Loads environment variables from `.env` and resolves canonical project paths (ROOT, DATA_DIR, PUBLIC_DIR, SCHEMA_FILE, ORIGINAL_XLSX).
Where used: Imported by `app.db`, `app.main`, `app.stock`, `app.gemini`, `app.training`, and `scripts/seed.py`.
Workflow role: Acts as the central configuration layer so all backend modules share consistent paths and credentials across local and Docker runs.
"""
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv is optional for the tests
    load_dotenv = None

ROOT = Path(__file__).resolve().parent.parent  # Resolve project root two levels above app/config.py
if load_dotenv is not None:
    load_dotenv(ROOT / ".env")  # does not replace variables that are already set

DATA_DIR = ROOT / "data"
PUBLIC_DIR = ROOT / "public"
SCHEMA_FILE = ROOT / "schema.sql"
ORIGINAL_XLSX = ROOT / "scripts" / "Online Retail.xlsx"


def env(name: str, default: str = "") -> str:
    # Read an environment variable safely, trimming surrounding whitespace if present
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip()


def project_path(value: str) -> Path:
    # Keep absolute paths as-is (e.g., /etc/ssl/cert.pem); resolve relative paths from project root
    path = Path(value)
    return path if path.is_absolute() else ROOT / path
