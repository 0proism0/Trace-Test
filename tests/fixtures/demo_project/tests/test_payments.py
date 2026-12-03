from app import cart, db, inventory, payments


def setup_function():
    inventory.add_stock("p1", 10)


def test_checkout_creates_order():
    cart.add_item("pc1", "p1", 50.0)
    order = payments.checkout("pc1", "user1")
    assert order["status"] == "paid"
    assert order["amount"] == 54.0  # 50 + 8% tax


def test_checkout_empty_cart_raises():
    try:
        payments.checkout("empty-cart", "user1")
        assert False, "should raise"
    except ValueError:
        pass


def test_checkout_sends_confirmation_with_subject():
    cart.add_item("pc2", "p1", 20.0)
    payments.checkout("pc2", "user2")
    notes = db.all_rows("notifications")
    # assert against the literal string: if the constant changes, this must break
    assert any(n["subject"] == "Your order is confirmed" for n in notes)


def test_checkout_clears_cart():
    cart.add_item("pc3", "p1", 20.0)
    payments.checkout("pc3", "user3")
    assert cart.subtotal("pc3") == 0.0


def test_refund():
    cart.add_item("pc4", "p1", 20.0)
    order = payments.checkout("pc4", "user4")
    refunded = payments.refund(order["order_id"])
    assert refunded["status"] == "refunded"


def test_double_refund_raises():
    cart.add_item("pc5", "p1", 20.0)
    order = payments.checkout("pc5", "user5")
    payments.refund(order["order_id"])
    try:
        payments.refund(order["order_id"])
        assert False, "should raise"
    except ValueError:
        pass


def test_refund_unknown_order_raises():
    try:
        payments.refund("o999")
        assert False, "should raise"
    except ValueError:
        pass


def test_order_history():
    cart.add_item("pc6", "p1", 20.0)
    payments.checkout("pc6", "user6")
    cart.add_item("pc7", "p1", 30.0)
    payments.checkout("pc7", "user6")
    assert len(payments.order_history("user6")) == 2
    assert len(payments.order_history("other")) == 0
