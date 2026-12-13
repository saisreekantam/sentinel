def test_catalogue_is_seeded(client):
    products = client.get("/products").json()
    assert len(products) == 6
    assert {"id", "sku", "name", "price", "stock"} <= products[0].keys()


def test_get_product_and_404(client):
    assert client.get("/products/1").json()["sku"] == "SKU-001"
    assert client.get("/products/999").status_code == 404


def test_reserve_decrements_stock(client):
    before = client.get("/products/1").json()["stock"]
    r = client.post("/reserve", json={"product_id": 1, "quantity": 3})
    assert r.status_code == 200
    assert r.json()["remaining"] == before - 3
    assert r.json()["unit_price"] == 4999.0
    assert client.get("/products/1").json()["stock"] == before - 3


def test_reserve_invalidates_catalogue_cache(client):
    client.get("/products")  # warm cache
    client.post("/reserve", json={"product_id": 2, "quantity": 5})
    stock = {p["id"]: p["stock"] for p in client.get("/products").json()}
    assert stock[2] == 115


def test_insufficient_stock_is_409_and_unchanged(client):
    r = client.post("/reserve", json={"product_id": 3, "quantity": 16})
    assert r.status_code == 409
    assert client.get("/products/3").json()["stock"] == 15


def test_reserve_unknown_product_404(client):
    assert client.post("/reserve", json={"product_id": 999, "quantity": 1}).status_code == 404


def test_invalid_quantity_rejected(client):
    assert client.post("/reserve", json={"product_id": 1, "quantity": 0}).status_code == 422


def test_release_restores_stock(client):
    client.post("/reserve", json={"product_id": 4, "quantity": 10})
    r = client.post("/release", json={"product_id": 4, "quantity": 10})
    assert r.json()["remaining"] == 80


# Concurrent oversell protection needs real row locking, so it is tested
# against Postgres in tests/integration (SQLite's shared test connection can't).


def test_platform_endpoints(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}
    assert client.get("/version").json()["service"] in ("inventory", "unknown")
    assert "http_requests_total" in client.get("/metrics").text
