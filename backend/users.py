"""
QDD - User management
Stores users (admin / normal) with directory permissions.
Password stored as sha256(salt+password), format "salt$hash".
"""
import hashlib
import json
import secrets
from pathlib import Path

from config import DATA_DIR

USERS_PATH = DATA_DIR / "users.json"

DEFAULT_ADMIN = "admin"
DEFAULT_ADMIN_PW = "admin123"


def _hash(pw: str, salt: str) -> str:
    return hashlib.sha256((salt + pw).encode("utf-8")).hexdigest()


def _new_pw(pw: str) -> str:
    salt = secrets.token_hex(8)
    return f"{salt}${_hash(pw, salt)}"


def load_users() -> dict:
    if USERS_PATH.exists():
        try:
            data = json.loads(USERS_PATH.read_text(encoding="utf-8"))
            if data.get("users"):
                return data
        except Exception:
            pass
    # create default admin on first run
    users = {"users": [{
        "username": DEFAULT_ADMIN,
        "password": _new_pw(DEFAULT_ADMIN_PW),
        "role": "admin",
        "allowed_roots": [],
    }]}
    save_users(users)
    return users


def save_users(users: dict) -> None:
    USERS_PATH.write_text(json.dumps(users, ensure_ascii=False, indent=2),
                          encoding="utf-8")


def verify_user(username: str, password: str):
    """Return user dict (without password) if credentials match, else None."""
    users = load_users()
    for u in users.get("users", []):
        if u["username"] == username:
            stored = u.get("password", "")
            if "$" in stored:
                salt, h = stored.split("$", 1)
                if _hash(password, salt) == h:
                    return {"username": u["username"],
                            "role": u["role"],
                            "allowed_roots": list(u.get("allowed_roots", []))}
    return None


def verify_password(username: str, password: str) -> bool:
    """Check one user's password without creating sessions (used by 修改密码)."""
    u = find_user(username)
    if not u:
        return False
    stored = u.get("password", "")
    if "$" not in stored:
        return False
    salt, h = stored.split("$", 1)
    return _hash(password, salt) == h


def find_user(username: str):
    users = load_users()
    for u in users.get("users", []):
        if u["username"] == username:
            return u
    return None


def set_password(user: dict, new_pw: str) -> None:
    user["password"] = _new_pw(new_pw)
