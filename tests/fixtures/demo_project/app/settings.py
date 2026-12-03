"""Settings loader. Reads config/settings.yaml (dependency-free mini-parser)."""

from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "settings.yaml"


def _parse_simple_yaml(text: str) -> dict:
    """Parse a flat/nested-by-indent two-level yaml subset."""
    result: dict = {}
    current_section: str | None = None
    for raw in text.splitlines():
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        indented = raw.startswith("  ")
        key, _, value = raw.strip().partition(":")
        key, value = key.strip(), value.strip()
        if indented and current_section:
            result[current_section][key] = value
        elif value == "":
            result[key] = {}
            current_section = key
        else:
            result[key] = value
            current_section = None
    return result


def load_settings() -> dict:
    return _parse_simple_yaml(CONFIG_PATH.read_text())


def get_setting(key: str, default: str | None = None) -> str | None:
    settings = load_settings()
    value = settings.get(key, default)
    return value if isinstance(value, str) else default
