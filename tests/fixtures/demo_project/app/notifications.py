"""Notification layer. Imported by auth, cart, payments, inventory."""

from app import db
from app.constants import ORDER_CONFIRMED_SUBJECT, WELCOME_MESSAGE


def send(user_id: str, subject: str, body: str) -> dict:
    note = {"user_id": user_id, "subject": subject, "body": body, "sent": True}
    notes = db.all_rows("notifications")
    note_id = f"n{len(notes) + 1}"
    db.insert("notifications", note_id, note)
    return note


def send_welcome(user_id: str) -> dict:
    return send(user_id, "Welcome!", WELCOME_MESSAGE)


def send_order_confirmation(user_id: str, order_id: str, total: float) -> dict:
    body = f"Order {order_id} confirmed. Total: {total:.2f}"
    return send(user_id, ORDER_CONFIRMED_SUBJECT, body)


def send_low_stock_alert(user_id: str, sku: str) -> dict:
    return send(user_id, "Low stock", f"Item {sku} is running low.")


def sent_to(user_id: str) -> list[dict]:
    return [n for n in db.all_rows("notifications") if n["user_id"] == user_id]
