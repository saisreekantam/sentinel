"""End-to-end tests against the running Compose stack (real Postgres + Redis).

Run: docker compose up -d --build && pytest tests/integration
The stack is reached through the frontend port; internal services are reached
with `docker compose exec`-free URLs exposed only for tests via SHOP_* env vars.
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

FRONTEND = os.environ.get("SHOP_FRONTEND_URL", "http://localhost:8088")
ORDERS = os.environ.get("SHOP_ORDERS_URL", "http://localhost:18001")
INVENTORY = os.environ.get("SHOP_INVENTORY_URL", "http://localhost:18002")
CARD = "4111111111111111"


@pytest.fixture(scope="session", autouse=True)
def stack_ready():
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            if all(httpx.get(f"{u}/readyz", timeout=2).status_code == 200 for u in (FRONTEND, ORDERS, INVENTORY)):
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    pytest.fail("shop stack did not become ready")


def stock(pid: int) -> int:
    return httpx.get(f"{INVENTORY}/products/{pid}").json()["stock"]


def test_storefront_renders():
    r = httpx.get(FRONTEND)
    assert r.status_code == 200
    assert "Sentinel Shop" in r.text and "Mechanical Keyboard" in r.text


def test_order_flow_through_all_services():
    before = stock(2)
    r = httpx.post(f"{ORDERS}/orders", json={"product_id": 2, "quantity": 1, "card_number": CARD})
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "confirmed"
    assert stock(2) == before - 1


def test_declined_payment_does_not_consume_stock():
    before = stock(2)
    r = httpx.post(f"{ORDERS}/orders", json={"product_id": 2, "quantity": 1, "card_number": "4111111111110000"})
    assert r.status_code == 402
    assert stock(2) == before


def test_buy_via_frontend_form():
    r = httpx.post(f"{FRONTEND}/buy", data={"product_id": 4, "quantity": 1, "card_number": CARD}, follow_redirects=False)
    assert r.status_code == 303 and "confirmed" in r.headers["location"]


def test_concurrent_orders_never_oversell():
    # Drain product 3 down to exactly 5 units, then fire 20 concurrent single-unit orders.
    left = stock(3)
    if left > 5:
        httpx.post(f"{INVENTORY}/reserve", json={"product_id": 3, "quantity": left - 5}).raise_for_status()
    elif left < 5:
        httpx.post(f"{INVENTORY}/release", json={"product_id": 3, "quantity": 5 - left}).raise_for_status()

    def buy(_):
        return httpx.post(f"{INVENTORY}/reserve", json={"product_id": 3, "quantity": 1}, timeout=10).status_code

    with ThreadPoolExecutor(10) as pool:
        codes = list(pool.map(buy, range(20)))
    assert codes.count(200) == 5
    assert codes.count(409) == 15
    assert stock(3) == 0
    httpx.post(f"{INVENTORY}/release", json={"product_id": 3, "quantity": 15})  # restore for reruns
