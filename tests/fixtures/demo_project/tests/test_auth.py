from app import auth, db
from app.constants import MAX_LOGIN_ATTEMPTS


def test_register_creates_user():
    user = auth.register("alice", "pw123")
    assert user["user_id"] == "alice"
    assert db.get("users", "alice") is not None


def test_register_sends_welcome_notification():
    auth.register("bob", "pw")
    notes = db.all_rows("notifications")
    assert any("Welcome" in n["subject"] for n in notes)


def test_register_duplicate_raises():
    auth.register("carol", "pw")
    try:
        auth.register("carol", "other")
        assert False, "should raise"
    except ValueError:
        pass


def test_login_success():
    auth.register("dave", "secret")
    assert auth.login("dave", "secret") is True


def test_login_wrong_password():
    auth.register("erin", "secret")
    assert auth.login("erin", "nope") is False


def test_login_unknown_user():
    assert auth.login("ghost", "pw") is False


def test_account_locks_after_max_attempts():
    auth.register("frank", "secret")
    for _ in range(MAX_LOGIN_ATTEMPTS):
        auth.login("frank", "wrong")
    assert auth.is_locked("frank") is True
    assert auth.login("frank", "secret") is False


def test_attempts_reset_on_success():
    auth.register("grace", "secret")
    auth.login("grace", "wrong")
    auth.login("grace", "secret")
    user = db.get("users", "grace")
    assert user["attempts"] == 0


def test_change_password():
    auth.register("heidi", "old")
    assert auth.change_password("heidi", "old", "new") is True
    assert auth.login("heidi", "new") is True


def test_change_password_wrong_old():
    auth.register("ivan", "old")
    assert auth.change_password("ivan", "bad", "new") is False
