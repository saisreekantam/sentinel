"""Inventory service: product catalogue and stock reservations."""

import json

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Column, Integer, MetaData, Numeric, String, Table, select, update

from shopcommon import create_app, get_logger, settings
from shopcommon.cache import Cache
from shopcommon.db import make_engine, ping

log = get_logger("inventory")

metadata = MetaData()
products = Table(
    "products",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("sku", String(32), unique=True, nullable=False),
    Column("name", String(120), nullable=False),
    Column("price", Numeric(10, 2), nullable=False),
    Column("stock", Integer, nullable=False),
)

SEED = [
    ("SKU-001", "Mechanical Keyboard", 4999.00, 50),
    ("SKU-002", "Wireless Mouse", 1299.00, 120),
    ("SKU-003", "27in 4K Monitor", 28999.00, 15),
    ("SKU-004", "USB-C Hub", 2499.00, 80),
    ("SKU-005", "Noise-Cancelling Headphones", 17999.00, 25),
    ("SKU-006", "Laptop Stand", 1899.00, 60),
]

engine = make_engine()
cache = Cache(settings.redis_url, namespace="inventory")
CATALOG_KEY = "catalog"


def init_db() -> None:
    metadata.create_all(engine)
    with engine.begin() as conn:
        if conn.execute(select(products.c.id).limit(1)).first() is None:
            conn.execute(
                products.insert(),
                [{"sku": s, "name": n, "price": p, "stock": q} for s, n, p, q in SEED],
            )
            log.info("seeded product catalogue", extra={"count": len(SEED)})


def _row(r) -> dict:
    return {"id": r.id, "sku": r.sku, "name": r.name, "price": float(r.price), "stock": r.stock}


app = create_app("inventory", readiness_check=lambda: ping(engine), on_startup=init_db)


class Reservation(BaseModel):
    product_id: int
    quantity: int = Field(gt=0, le=100)


@app.get("/products")
def list_products():
    cached = cache.get(CATALOG_KEY)
    if cached is not None:
        return json.loads(cached)
    with engine.connect() as conn:
        rows = [_row(r) for r in conn.execute(select(products).order_by(products.c.id))]
    cache.set(CATALOG_KEY, json.dumps(rows), ttl=5)
    return rows


@app.get("/products/{product_id}")
def get_product(product_id: int):
    with engine.connect() as conn:
        r = conn.execute(select(products).where(products.c.id == product_id)).first()
    if r is None:
        raise HTTPException(404, "product not found")
    return _row(r)


@app.post("/reserve")
def reserve(req: Reservation):
    # Single conditional UPDATE: no read-then-write race between concurrent orders.
    with engine.begin() as conn:
        result = conn.execute(
            update(products)
            .where(products.c.id == req.product_id, products.c.stock >= req.quantity)
            .values(stock=products.c.stock - req.quantity)
            .returning(products.c.price, products.c.stock)
        ).first()
        if result is None:
            exists = conn.execute(select(products.c.id).where(products.c.id == req.product_id)).first()
            if exists is None:
                raise HTTPException(404, "product not found")
            log.warning("insufficient stock", extra={"product_id": req.product_id, "quantity": req.quantity})
            raise HTTPException(409, "insufficient stock")
    cache.delete(CATALOG_KEY)
    log.info("stock reserved", extra={"product_id": req.product_id, "quantity": req.quantity, "remaining": result.stock})
    return {"product_id": req.product_id, "quantity": req.quantity, "unit_price": float(result.price), "remaining": result.stock}


@app.post("/release")
def release(req: Reservation):
    with engine.begin() as conn:
        result = conn.execute(
            update(products)
            .where(products.c.id == req.product_id)
            .values(stock=products.c.stock + req.quantity)
            .returning(products.c.stock)
        ).first()
    if result is None:
        raise HTTPException(404, "product not found")
    cache.delete(CATALOG_KEY)
    log.info("stock released", extra={"product_id": req.product_id, "quantity": req.quantity})
    return {"product_id": req.product_id, "remaining": result.stock}
