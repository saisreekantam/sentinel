from app import main
from shopcommon.cache import CacheUnavailable

CARD_OK = "4111111111111111"
CARD_DECLINED = "4111111111110000"


def charge(client, ref="ord-1", amount=100.0, card=CARD_OK):
    return client.post("/charge", json={"order_ref": ref, "amount": amount, "card_number": card})


def test_approved_charge(client):
    r = charge(client)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "approved"
    assert body["card_last4"] == "1111"
    assert "card_number" not in body


def test_declined_card(client):
    assert charge(client, card=CARD_DECLINED).json()["status"] == "declined"


def test_idempotent_replay_returns_same_payment(client):
    first = charge(client, ref="ord-x").json()
    second = charge(client, ref="ord-x").json()
    assert first["payment_id"] == second["payment_id"]


def test_db_dedupes_when_cache_lost_key(client):
    first = charge(client, ref="ord-y").json()
    main.idempotency.delete("charge:ord-y")
    assert charge(client, ref="ord-y").json()["payment_id"] == first["payment_id"]


def test_lookup_payment(client):
    charge(client, ref="ord-z", amount=42.5)
    r = client.get("/payments/ord-z")
    assert r.status_code == 200 and r.json()["amount"] == 42.5
    assert client.get("/payments/missing").status_code == 404


def test_validation(client):
    assert charge(client, card="12ab").status_code == 422
    assert charge(client, amount=0).status_code == 422


def test_redis_down_fails_closed(client, monkeypatch):
    def boom(*_a, **_k):
        raise CacheUnavailable("connection refused")

    monkeypatch.setattr(main.idempotency, "get", boom)
    assert charge(client, ref="ord-r").status_code == 503
