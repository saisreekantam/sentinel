"""Payments service: mock card charges with idempotency.

Redis holds the idempotency keys, so a retried charge for the same order is
never billed twice. Because of that, Redis is a hard dependency: if Redis is
down, charges fail with 503 instead of risking a double charge.
"""

import json
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, MetaData, Numeric, String, Table, select

from shopcommon import create_app, get_logger, settings
from shopcommon.cache import Cache, CacheUnavailable
from shopcommon.db import make_engine, ping

log = get_logger("payments")

metadata = MetaData()
payments = Table(
    "payments",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("order_ref", String(64), unique=True, nullable=False),
    Column("amount", Numeric(12, 2), nullable=False),
    Column("card_last4", String(4), nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

engine = make_engine()
idempotency = Cache(settings.redis_url, namespace="payments", required=True)

DECLINED_CARD_SUFFIX = "0000"


def readiness() -> None:
    ping(engine)
    idempotency.ping()


app = create_app("payments", readiness_check=readiness, on_startup=lambda: metadata.create_all(engine))


class Charge(BaseModel):
    order_ref: str = Field(min_length=1, max_length=64)
    amount: float = Field(gt=0)
    card_number: str = Field(pattern=r"^\d{12,19}$")


def _charge_doc(r) -> dict:
    return {
        "payment_id": r.id,
        "order_ref": r.order_ref,
        "amount": float(r.amount),
        "card_last4": r.card_last4,
        "status": r.status,
    }


@app.post("/charge")
def charge(req: Charge):
    key = f"charge:{req.order_ref}"
    try:
        previous = idempotency.get(key)
        if previous:
            log.info("idempotent replay", extra={"order_ref": req.order_ref})
            return json.loads(previous)
    except CacheUnavailable:
        raise HTTPException(503, "payment idempotency store unavailable")

    status = "declined" if req.card_number.endswith(DECLINED_CARD_SUFFIX) else "approved"
    pid = str(uuid.uuid4())
    with engine.begin() as conn:
        existing = conn.execute(select(payments).where(payments.c.order_ref == req.order_ref)).first()
        if existing is not None:  # Redis lost the key, but the DB remembers
            return _charge_doc(existing)
        conn.execute(
            payments.insert().values(
                id=pid,
                order_ref=req.order_ref,
                amount=req.amount,
                card_last4=req.card_number[-4:],
                status=status,
                created_at=datetime.now(timezone.utc),
            )
        )
    doc = {"payment_id": pid, "order_ref": req.order_ref, "amount": req.amount, "card_last4": req.card_number[-4:], "status": status}
    try:
        idempotency.set(key, json.dumps(doc), ttl=24 * 3600)
    except CacheUnavailable:
        # The charge is already recorded in the DB; a later retry finds it there.
        pass
    (log.warning if status == "declined" else log.info)(
        f"payment {status}", extra={"order_ref": req.order_ref, "amount": req.amount, "payment_status": status}
    )
    return doc


@app.get("/payments/{order_ref}")
def get_payment(order_ref: str):
    with engine.connect() as conn:
        r = conn.execute(select(payments).where(payments.c.order_ref == order_ref)).first()
    if r is None:
        raise HTTPException(404, "payment not found")
    return _charge_doc(r)
