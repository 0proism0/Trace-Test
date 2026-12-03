"""Shared in-memory database layer. Imported by every module."""

_store: dict[str, dict] = {}


def reset() -> None:
    _store.clear()


def insert(table: str, key: str, value: dict) -> None:
    _store.setdefault(table, {})[key] = dict(value)


def get(table: str, key: str) -> dict | None:
    row = _store.get(table, {}).get(key)
    return dict(row) if row is not None else None


def update(table: str, key: str, patch: dict) -> None:
    _store.setdefault(table, {}).setdefault(key, {}).update(patch)


def delete(table: str, key: str) -> bool:
    return _store.get(table, {}).pop(key, None) is not None


def all_rows(table: str) -> list[dict]:
    return [dict(v) for v in _store.get(table, {}).values()]
