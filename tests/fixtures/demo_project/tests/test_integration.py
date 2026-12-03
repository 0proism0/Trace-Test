"""End-to-end flows crossing many modules (wide traces)."""

from app import auth, cart, db, inventory, payments


def test_full_purchase_flow():
    auth.register("buyer", "pw")
    inventory.add_stock("widget", 5)
    cart.add_item("bc1", "widget", 200.0, 1)
    order = payments.checkout("bc1", "buyer")
    # 200 - 20 discount + 8% tax on 180 = 194.4
    assert order["amount"] == 194.4
    notes = db.all_rows("notifications")
    subjects = [n["subject"] for n in notes]
    assert any("Welcome" in s for s in subjects)
    assert any("confirmed" in s for s in subjects)


def test_stock_depleted_after_purchase():
    inventory.add_stock("gadget", 2)
    cart.add_item("bc2", "gadget", 10.0, 2)
    payments.checkout("bc2", "buyer2")
    assert inventory.check_stock("gadget", 1) is False


def test_register_then_login_then_buy():
    auth.register("carol2", "pw")
    assert auth.login("carol2", "pw") is True
    inventory.add_stock("thing", 3)
    cart.add_item("bc3", "thing", 15.0)
    order = payments.checkout("bc3", "carol2")
    history = payments.order_history("carol2")
    assert history[0]["order_id"] == order["order_id"]


def test_settings_loader_reads_config():
    from app.settings import get_setting, load_settings

    settings = load_settings()
    assert settings["shop_name"] == "DemoShop"
    assert get_setting("default_currency") == "USD"
    assert settings["email"]["smtp_host"] == "localhost"
