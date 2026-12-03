from app import db, inventory


def test_add_stock():
    item = inventory.add_stock("s1", 10)
    assert item["qty"] == 10


def test_add_stock_accumulates():
    inventory.add_stock("s2", 5)
    inventory.add_stock("s2", 5)
    assert inventory.available("s2") == 10


def test_check_stock_unknown_sku():
    assert inventory.check_stock("nope", 1) is False


def test_check_stock_available():
    inventory.add_stock("s3", 5)
    assert inventory.check_stock("s3", 5) is True
    assert inventory.check_stock("s3", 6) is False


def test_reserve_reduces_availability():
    inventory.add_stock("s4", 10)
    inventory.reserve("s4", 4)
    assert inventory.available("s4") == 6


def test_reserve_sends_low_stock_alert():
    inventory.add_stock("s5", 6)
    inventory.reserve("s5", 2)  # 4 left <= LOW_STOCK_LEVEL 5
    notes = db.all_rows("notifications")
    assert any("Low stock" in n["subject"] for n in notes)


def test_release_restores_availability():
    inventory.add_stock("s6", 10)
    inventory.reserve("s6", 5)
    inventory.release("s6", 3)
    assert inventory.available("s6") == 8


def test_available_unknown_sku():
    assert inventory.available("ghost") == 0
