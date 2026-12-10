"""Authentication: registration, login with lockout."""

import hashlib

from app import db
from app.constants import MAX_LOGIN_ATTEMPTS
from app.notifications import send_welcome


def _hash(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()


def register(user_id: str, password: str) -> dict:
    if db.get("users", user_id) is not None:
        raise ValueError("user exists")
    user = {"user_id": user_id, "pw_hash": _hash(password), "attempts": 0, "locked": False}
    db.insert("users", user_id, user)
    send_welcome(user_id)
    return user


def login(user_id: str, password: str) -> bool:
    user = db.get("users", user_id)
    if user is None or user["locked"]:
        return False
    if user["pw_hash"] == _hash(password):
        db.update("users", user_id, {"attempts": 0})
        return True
    attempts = user["attempts"] + 1
    locked = attempts >= MAX_LOGIN_ATTEMPTS
    db.update("users", user_id, {"attempts": attempts, "locked": locked})
    return False


def change_password(user_id: str, old: str, new: str) -> bool:
    user = db.get("users", user_id)
    if user is None or user["pw_hash"] != _hash(old):
        return False
    db.update("users", user_id, {"pw_hash": _hash(new)})
    return True


def is_locked(user_id: str) -> bool:
    user = db.get("users", user_id)
    return bool(user and user["locked"])
