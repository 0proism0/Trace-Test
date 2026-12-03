from app import db, notifications


def test_send_stores_notification():
    notifications.send("u1", "Hi", "Body")
    assert len(db.all_rows("notifications")) == 1


def test_send_welcome_uses_constant():
    note = notifications.send_welcome("u2")
    # literal: changing WELCOME_MESSAGE in constants must break this test
    assert note["body"] == "Welcome to DemoShop!"


def test_order_confirmation_format():
    note = notifications.send_order_confirmation("u3", "o42", 99.5)
    # literal: changing ORDER_CONFIRMED_SUBJECT in constants must break this test
    assert note["subject"] == "Your order is confirmed"
    assert "o42" in note["body"]
    assert "99.50" in note["body"]


def test_low_stock_alert():
    note = notifications.send_low_stock_alert("admin", "sku9")
    assert "sku9" in note["body"]


def test_sent_to_filters_by_user():
    notifications.send("u4", "A", "x")
    notifications.send("u5", "B", "y")
    notifications.send("u4", "C", "z")
    assert len(notifications.sent_to("u4")) == 2
    assert len(notifications.sent_to("u5")) == 1
