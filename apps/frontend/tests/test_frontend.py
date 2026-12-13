from app import main


def test_index_renders_products_orders_and_build_info(client):
    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert "Mechanical Keyboard" in html
    assert "abcdef12" in html
    assert main.STORE_BANNER in html
    assert "commit" in html and "build #" in html


def test_index_degrades_when_inventory_down(client, fake):
    fake.inventory_up = False
    r = client.get("/")
    assert r.status_code == 503
    assert "Catalogue unavailable" in r.text
    assert "abcdef12" in r.text  # orders still shown


def test_buy_success_redirects_with_message(client, fake):
    r = client.post("/buy", data={"product_id": 1, "quantity": 2, "card_number": "4111111111111111"}, follow_redirects=False)
    assert r.status_code == 303
    assert "confirmed" in r.headers["location"]
    assert fake.orders_seen == [{"product_id": 1, "quantity": 2, "card_number": "4111111111111111"}]


def test_buy_declined(client, fake):
    fake.order_status = 402
    r = client.post("/buy", data={"product_id": 1, "card_number": "4111111111110000"}, follow_redirects=False)
    assert "declined" in r.headers["location"]


def test_buy_out_of_stock(client, fake):
    fake.order_status = 409
    r = client.post("/buy", data={"product_id": 1, "card_number": "4111111111111111"}, follow_redirects=False)
    assert "stock" in r.headers["location"]
