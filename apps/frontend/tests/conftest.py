import json
import os

os.environ["FAULT_FILE"] = "/nonexistent/faults.json"

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from shopcommon import ServiceClient  # noqa: E402


class FakeBackends:
    def __init__(self):
        self.inventory_up = True
        self.order_status = 201
        self.orders_seen: list[dict] = []

    def inventory(self, request):
        if not self.inventory_up:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json=[{"id": 1, "sku": "SKU-001", "name": "Mechanical Keyboard", "price": 4999.0, "stock": 50}])

    def orders(self, request):
        if request.method == "GET":
            return httpx.Response(200, json=[{"order_id": "abcdef123456", "product_id": 1, "quantity": 1, "total": 4999.0, "status": "confirmed"}])
        self.orders_seen.append(json.loads(request.content))
        if self.order_status == 201:
            return httpx.Response(201, json={"order_id": "abcdef123456", "status": "confirmed", "total": 4999.0, "payment_id": "p1"})
        return httpx.Response(self.order_status, json={"detail": "x"})


@pytest.fixture()
def fake():
    return FakeBackends()


@pytest.fixture()
def client(fake, monkeypatch):
    monkeypatch.setattr(main, "inventory", ServiceClient("inventory", "http://inventory", transport=httpx.MockTransport(fake.inventory)))
    monkeypatch.setattr(main, "orders", ServiceClient("orders", "http://orders", transport=httpx.MockTransport(fake.orders)))
    with TestClient(main.app) as c:
        yield c
