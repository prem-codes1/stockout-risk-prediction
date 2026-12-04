"""MySQL connection (SQLAlchemy with the PyMySQL driver)."""
import threading

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

from .config import SCHEMA_FILE, env, project_path

_engine = None
_lock = threading.Lock()


class DatabaseNotConfigured(RuntimeError):
    pass


def _connect_args() -> dict:
    ca = env("MYSQL_SSL_CA")
    if ca:
        return {"ssl": {"ca": str(project_path(ca))}}
    if env("MYSQL_SSL").lower() in ("true", "1", "yes"):
        return {"ssl": {"check_hostname": True}}
    return {}


def get_engine():
    global _engine
    with _lock:
        if _engine is None:
            host = env("MYSQL_HOST")
            if not host:
                raise DatabaseNotConfigured("MYSQL_HOST is not set. Add the MySQL settings to your .env file.")
            url = URL.create(
                "mysql+pymysql",
                username=env("MYSQL_USER", "root"),
                password=env("MYSQL_PASSWORD"),
                host=host,
                port=int(env("MYSQL_PORT", "3306") or 3306),
                database=env("MYSQL_DATABASE", "retail_stockout"),
                query={"charset": "utf8mb4"},
            )
            _engine = create_engine(url, pool_pre_ping=True, pool_recycle=300, pool_size=5,
                                    max_overflow=5, connect_args=_connect_args())
    return _engine


def apply_schema() -> None:
    """Create any missing tables from schema.sql. Existing tables and data are not changed."""
    lines = [l for l in SCHEMA_FILE.read_text(encoding="utf-8").splitlines() if not l.strip().startswith("--")]
    statements = [s.strip() for s in "\n".join(lines).split(";") if s.strip()]
    with get_engine().begin() as conn:
        for statement in statements:
            conn.exec_driver_sql(statement)


def run(sql: str, **params) -> list:
    """Read query -> list of dict rows."""
    with get_engine().connect() as conn:
        return [dict(row) for row in conn.execute(text(sql), params).mappings().all()]


def execute(sql: str, **params) -> int:
    """Write query -> number of rows changed."""
    with get_engine().begin() as conn:
        return conn.execute(text(sql), params).rowcount
