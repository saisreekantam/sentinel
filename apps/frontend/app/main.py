"""Frontend: server-rendered storefront.

The page footer shows the git commit and Jenkins build that produced the running
image, so a pipeline run can be confirmed by refreshing the browser.
"""

import os
from pathlib import Path
from urllib.parse import quote

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from shopcommon import ServiceClient, create_app, get_logger, settings
from shopcommon.http import DownstreamError

log = get_logger("frontend")

# Edit this line and push to see the CI/CD pipeline roll out a visible change.
STORE_BANNER = "Welcome to Sentinel Shop — winter sale: free shipping on every order!"

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
orders = ServiceClient("orders", os.environ.get("ORDERS_URL", "http://orders:8000"))
inventory = ServiceClient("inventory", os.environ.get("INVENTORY_URL", "http://inventory:8000"))

app = create_app("frontend")


@app.get("/", response_class=HTMLResponse)
def index(request: Request, msg: str | None = None, level: str = "info"):
    errors: list[str] = []
    products: list[dict] = []
    recent: list[dict] = []
    try:
        products = inventory.get("/products").json()
    except DownstreamError as exc:
        errors.append(f"Catalogue unavailable ({exc.detail})")
    try:
        recent = orders.get("/orders", params={"limit": 8}).json()
    except DownstreamError as exc:
        errors.append(f"Order history unavailable ({exc.detail})")
    names = {p["id"]: p["name"] for p in products}
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "banner": STORE_BANNER,
            "products": products,
            "orders": recent,
            "names": names,
            "msg": msg,
            "level": level,
            "errors": errors,
            "settings": settings,
        },
        status_code=200 if not errors else 503,
    )


@app.post("/buy")
def buy(product_id: int = Form(...), quantity: int = Form(1), card_number: str = Form(...)):
    try:
        res = orders.post("/orders", json={"product_id": product_id, "quantity": quantity, "card_number": card_number})
    except DownstreamError as exc:
        return _back(f"Order failed: {exc.detail}. Please try again.", "error")
    if res.status_code == 201:
        body = res.json()
        return _back(f"Order {body['order_id'][:8]} confirmed — total ₹{body['total']:,.2f}", "success")
    if res.status_code == 402:
        return _back("Payment declined by the card issuer.", "error")
    if res.status_code == 409:
        return _back("Sorry, not enough stock for that quantity.", "error")
    if res.status_code == 422:
        return _back("Please enter a valid card number (12–19 digits).", "error")
    return _back(f"Order failed (HTTP {res.status_code}).", "error")


def _back(msg: str, level: str) -> RedirectResponse:
    return RedirectResponse(f"/?msg={quote(msg)}&level={level}", status_code=303)
