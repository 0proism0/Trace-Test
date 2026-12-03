"""Inventory: stock levels, reservations, low-stock alerts."""

from app import db
from app.notifications import send_low_stock_alert

LOW_STOCK_LEVEL = 5


def add_stock(sku: str, qty: int) -> dict:
    item = db.get("inventory", sku) or {"sku": sku, "qty": 0, "reserved": 0}
    item["qty"] += qty
    db.insert("inventory", sku, item)
    return item


def check_stock(sku: str, qty: int) -> bool:
    item = db.get("inventory", sku)
    if item is None:
        return False
    return item["qty"] - item["reserved"] >= qty


def reserve(sku: str, qty: int) -> None:
    item = db.get("inventory", sku)
    if item is None:
        raise ValueError(f"unknown sku {sku}")
    item["reserved"] += qty
    db.insert("inventory", sku, item)
    if item["qty"] - item["reserved"] <= LOW_STOCK_LEVEL:
        send_low_stock_alert("admin", sku)


def release(sku: str, qty: int) -> None:
    item = db.get("inventory", sku)
    if item is None:
        return
    item["reserved"] = max(0, item["reserved"] - qty)
    db.insert("inventory", sku, item)


def available(sku: str) -> int:
    item = db.get("inventory", sku)
    if item is None:
        return 0
    return item["qty"] - item["reserved"]
