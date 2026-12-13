CARD = "4111111111111111"


def order(client, pid=1, qty=2, card=CARD):
    return client.post("/orders", json={"product_id": pid, "quantity": qty, "card_number": card})


def test_successful_order(client, fake):
    r = order(client)
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "confirmed"
    assert body["total"] == 500.0
    assert fake.stock[1] == 8
    stored = client.get(f"/orders/{body['order_id']}").json()
    assert stored["status"] == "confirmed"


def test_declined_payment_releases_stock(client, fake):
    fake.payment_status = "declined"
    r = order(client)
    assert r.status_code == 402
    assert fake.stock[1] == 10
    assert fake.released == [(1, 2)]
    assert client.get("/orders").json()[0]["status"] == "payment_declined"


def test_payments_down_releases_stock_and_returns_503(client, fake):
    fake.payments_mode = "down"
    r = order(client)
    assert r.status_code == 503
    assert "payments" in r.json()["detail"]
    assert fake.stock[1] == 10


def test_payments_500_returns_502(client, fake):
    fake.payments_mode = "error500"
    assert order(client).status_code == 502
    assert fake.stock[1] == 10


def test_out_of_stock(client):
    assert order(client, qty=11).status_code == 409


def test_unknown_product(client):
    assert order(client, pid=42).status_code == 404


def test_list_orders_newest_first(client):
    ids = [order(client, qty=1).json()["order_id"] for _ in range(3)]
    listed = [o["order_id"] for o in client.get("/orders").json()]
    assert listed == ids[::-1]


def test_order_not_found(client):
    assert client.get("/orders/nope").status_code == 404


def test_request_id_propagates(client):
    r = client.get("/orders", headers={"X-Request-ID": "trace-123"})
    assert r.headers["X-Request-ID"] == "trace-123"
