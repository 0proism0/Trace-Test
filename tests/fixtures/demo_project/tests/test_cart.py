from app import cart, inventory


def setup_function():
    inventory.add_stock("sku1", 10)
    inventory.add_stock("sku2", 10)


def test_add_item():
    c = cart.add_item("c1", "sku1", 20.0, 2)
    assert len(c["items"]) == 1


def test_add_item_no_stock_raises():
    try:
        cart.add_item("c1", "unknown-sku", 5.0)
        assert False, "should raise"
    except ValueError:
        pass


def test_subtotal():
    cart.add_item("c2", "sku1", 10.0, 3)
    assert cart.subtotal("c2") == 30.0


def test_subtotal_empty_cart():
    assert cart.subtotal("nope") == 0.0


def test_no_discount_below_threshold():
    cart.add_item("c3", "sku1", 50.0, 1)
    assert cart.discount("c3") == 0.0


def test_discount_above_threshold():
    cart.add_item("c4", "sku1", 60.0, 2)  # 120 >= 100 threshold
    assert cart.discount("c4") == 12.0  # 10%


def test_tax_calculation():
    cart.add_item("c5", "sku1", 50.0, 1)
    assert cart.tax("c5") == 4.0  # 8% of 50


def test_total_with_discount_and_tax():
    cart.add_item("c6", "sku1", 100.0, 1)
    # subtotal 100, discount 10, tax 8% of 90 = 7.2, total 97.2
    assert cart.total("c6") == 97.2


def test_item_count():
    cart.add_item("c7", "sku1", 5.0, 2)
    cart.add_item("c7", "sku2", 5.0, 3)
    assert cart.item_count("c7") == 5


def test_clear_cart():
    cart.add_item("c8", "sku1", 5.0)
    cart.clear("c8")
    assert cart.subtotal("c8") == 0.0
