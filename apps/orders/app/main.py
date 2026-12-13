"""Orders service: reserves stock, charges payment, records the order.

Orchestrates the order flow (a small saga): if payment fails or is declined,
the stock reservation is released again.
"""

import os
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, Integer, MetaData, Numeric, String, Table, select

from shopcommon import ServiceClient, create_app, get_logger
from shopcommon.db import make_engine, ping
from shopcommon.http import DownstreamError

log = get_logger("orders")

metadata = MetaData()
orders = Table(
    "orders",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("product_id", Integer, nullable=False),
    Column("quantity", Integer, nullable=False),
    Column("total", Numeric(12, 2), nullable=False),
    Column("status", String(16), nullable=False),
    Column("payment_id", String(36)),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

engine = make_engine()
inventory = ServiceClient("inventory", os.environ.get("INVENTORY_URL", "http://inventory:8000"))
payments = ServiceClient("payments", os.environ.get("PAYMENTS_URL", "http://payments:8000"))

app = create_app("orders", readiness_check=lambda: ping(engine), on_startup=lambda: metadata.create_all(engine))


class OrderRequest(BaseModel):
    product_id: int
    quantity: int = Field(gt=0, le=100)
    card_number: str = Field(pattern=r"^\d{12,19}$")


def _doc(r) -> dict:
    return {
        "order_id": r.id,
        "product_id": r.product_id,
        "quantity": r.quantity,
        "total": float(r.total),
        "status": r.status,
        "payment_id": r.payment_id,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _release(product_id: int, quantity: int, order_id: str) -> None:
    try:
        inventory.post("/release", json={"product_id": product_id, "quantity": quantity})
    except DownstreamError:
        # Stock stays reserved. Logged as an error so it shows up as evidence.
        log.error("failed to release stock after payment failure", extra={"order_id": order_id, "product_id": product_id})


@app.post("/orders", status_code=201)
def create_order(req: OrderRequest):
    order_id = str(uuid.uuid4())

    res = inventory.post("/reserve", json={"product_id": req.product_id, "quantity": req.quantity})
    if res.status_code == 404:
        raise HTTPException(404, "product not found")
    if res.status_code == 409:
        raise HTTPException(409, "insufficient stock")
    res.raise_for_status()
    total = round(res.json()["unit_price"] * req.quantity, 2)

    try:
        pay = payments.post("/charge", json={"order_ref": order_id, "amount": total, "card_number": req.card_number})
    except DownstreamError:
        _release(req.product_id, req.quantity, order_id)
        raise
    if pay.status_code >= 400:
        _release(req.product_id, req.quantity, order_id)
        raise HTTPException(502, f"payment rejected request: HTTP {pay.status_code}")
    payment = pay.json()

    status = "confirmed" if payment["status"] == "approved" else "payment_declined"
    if status != "confirmed":
        _release(req.product_id, req.quantity, order_id)

    with engine.begin() as conn:
        conn.execute(
            orders.insert().values(
                id=order_id,
                product_id=req.product_id,
                quantity=req.quantity,
                total=total,
                status=status,
                payment_id=payment["payment_id"],
                created_at=datetime.now(timezone.utc),
            )
        )
    log.info("order " + status, extra={"order_id": order_id, "product_id": req.product_id, "total": total, "order_status": status})
    if status != "confirmed":
        raise HTTPException(402, {"order_id": order_id, "status": status})
    return {"order_id": order_id, "status": status, "total": total, "payment_id": payment["payment_id"]}


@app.get("/orders")
def list_orders(limit: int = 20):
    limit = max(1, min(limit, 100))
    with engine.connect() as conn:
        rows = conn.execute(select(orders).order_by(orders.c.created_at.desc()).limit(limit))
        return [_doc(r) for r in rows]


@app.get("/orders/{order_id}")
def get_order(order_id: str):
    with engine.connect() as conn:
        r = conn.execute(select(orders).where(orders.c.id == order_id)).first()
    if r is None:
        raise HTTPException(404, "order not found")
    return _doc(r)
