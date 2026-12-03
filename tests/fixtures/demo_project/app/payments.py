"""Payments: checkout, refunds. Depends on cart + notifications + db."""

from app import db
from app.cart import clear, total
from app.notifications import send_order_confirmation


def checkout(cart_id: str, user_id: str) -> dict:
    amount = total(cart_id)
    if amount <= 0:
        raise ValueError("empty cart")
    orders = db.all_rows("orders")
    order_id = f"o{len(orders) + 1}"
    order = {"order_id": order_id, "user_id": user_id, "amount": amount, "status": "paid"}
    db.insert("orders", order_id, order)
    send_order_confirmation(user_id, order_id, amount)
    clear(cart_id)
    return order


def refund(order_id: str) -> dict:
    order = db.get("orders", order_id)
    if order is None:
        raise ValueError("unknown order")
    if order["status"] == "refunded":
        raise ValueError("already refunded")
    db.update("orders", order_id, {"status": "refunded"})
    order["status"] = "refunded"
    return order


def order_history(user_id: str) -> list[dict]:
    return [o for o in db.all_rows("orders") if o["user_id"] == user_id]
