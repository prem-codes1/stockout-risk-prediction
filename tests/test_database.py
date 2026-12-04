"""Database checks. They run only when MYSQL_HOST is set in .env."""
import os

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("MYSQL_HOST"), reason="MYSQL_HOST not set")


def test_connect_and_search():
    from app import db, store
    db.apply_schema()
    names = [p["name"] for p in store.search_products_db("wh", 50)]
    assert "WHITE HANGING HEART T-LIGHT HOLDER" in names


def test_delete_removes_product_from_search():
    from app import db, store
    db.apply_schema()
    code = store.find_code("85123A")
    if not code:
        pytest.skip("product 85123A is not in the database")
    store.delete_product(code)
    assert store.find_code("85123A") is None
    assert "WHITE HANGING HEART T-LIGHT HOLDER" not in [p["name"] for p in store.search_products_db("wh", 50)]
