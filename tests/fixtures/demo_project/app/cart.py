"""Shopping cart: items, totals, discounts, tax."""

from app import db
from app.constants import DISCOUNT_RATE, DISCOUNT_THRESHOLD, TAX_RATE
from app.inventory import check_stock, reserve


def add_item(cart_id: str, sku: str, price: float, qty: int = 1) -> dict:
    if not check_stock(sku, qty):
        raise ValueError(f"insufficient stock for {sku}")
    cart = db.get("carts", cart_id) or {"cart_id": cart_id, "items": []}
    cart["items"].append({"sku": sku, "price": price, "qty": qty})
    db.insert("carts", cart_id, cart)
    reserve(sku, qty)
    return cart


def subtotal(cart_id: str) -> float:
    cart = db.get("carts", cart_id)
    if cart is None:
        return 0.0
    return sum(i["price"] * i["qty"] for i in cart["items"])


def discount(cart_id: str) -> float:
    sub = subtotal(cart_id)
    if sub >= DISCOUNT_THRESHOLD:
        return round(sub * DISCOUNT_RATE, 2)
    return 0.0


def tax(cart_id: str) -> float:
    return round((subtotal(cart_id) - discount(cart_id)) * TAX_RATE, 2)


def total(cart_id: str) -> float:
    return round(subtotal(cart_id) - discount(cart_id) + tax(cart_id), 2)


def item_count(cart_id: str) -> int:
    cart = db.get("carts", cart_id)
    if cart is None:
        return 0
    return sum(i["qty"] for i in cart["items"])


def clear(cart_id: str) -> None:
    db.delete("carts", cart_id)
