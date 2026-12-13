import json
import os

os.environ["DATABASE_URL"] = "sqlite://"
os.environ.pop("REDIS_URL", None)
os.environ["FAULT_FILE"] = "/nonexistent/faults.json"

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from shopcommon import ServiceClient  # noqa: E402


class FakeDownstream:
    """Stands in for inventory + payments. Tests tweak its behaviour."""

    def __init__(self):
        self.stock = {1: 10}
        self.price = {1: 250.0}
        self.payment_status = "approved"
        self.payments_mode = "ok"  # ok | down | error500
        self.released: list[tuple[int, int]] = []

    def inventory(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        pid, qty = body["product_id"], body["quantity"]
        if request.url.path == "/reserve":
            if pid not in self.stock:
                return httpx.Response(404, json={"detail": "product not found"})
            if self.stock[pid] < qty:
                return httpx.Response(409, json={"detail": "insufficient stock"})
            self.stock[pid] -= qty
            return httpx.Response(200, json={"product_id": pid, "quantity": qty, "unit_price": self.price[pid], "remaining": self.stock[pid]})
        if request.url.path == "/release":
            self.stock[pid] += qty
            self.released.append((pid, qty))
            return httpx.Response(200, json={"product_id": pid, "remaining": self.stock[pid]})
        return httpx.Response(404)

    def payments(self, request: httpx.Request) -> httpx.Response:
        if self.payments_mode == "down":
            raise httpx.ConnectError("connection refused", request=request)
        if self.payments_mode == "error500":
            return httpx.Response(500, json={"detail": "internal error"})
        body = json.loads(request.content)
        return httpx.Response(200, json={"payment_id": "pay-" + body["order_ref"][:8], "status": self.payment_status})


@pytest.fixture()
def fake():
    return FakeDownstream()


@pytest.fixture()
def client(fake, monkeypatch):
    monkeypatch.setattr(main, "inventory", ServiceClient("inventory", "http://inventory", transport=httpx.MockTransport(fake.inventory)))
    monkeypatch.setattr(main, "payments", ServiceClient("payments", "http://payments", transport=httpx.MockTransport(fake.payments)))
    main.metadata.drop_all(main.engine)
    with TestClient(main.app) as c:
        yield c
