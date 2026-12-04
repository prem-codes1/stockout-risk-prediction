"""Settings from the .env file (or the environment)."""
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv is optional for the tests
    load_dotenv = None

ROOT = Path(__file__).resolve().parent.parent
if load_dotenv is not None:
    load_dotenv(ROOT / ".env")  # does not replace variables that are already set

DATA_DIR = ROOT / "data"
PUBLIC_DIR = ROOT / "public"
SCHEMA_FILE = ROOT / "schema.sql"
ORIGINAL_XLSX = ROOT / "scripts" / "Online Retail.xlsx"


def env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip()


def project_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path
