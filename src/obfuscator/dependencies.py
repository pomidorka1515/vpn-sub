from __future__ import annotations

from importlib.util import find_spec

__all__: list[str] = ["missing_dependencies"]

# Direct project runtime dependencies and release obfuscator dependencies.
# Distribution names are not always their import names. Keep this in sync with
# [project].dependencies and the obfuscator requirements in pyproject.toml.
_DEPENDENCIES: dict[str, str] = {
    "fastjsonschema": "fastjsonschema",
    "requests": "requests",
    "pyTelegramBotAPI": "telebot",
    "Quart": "quart",
    "hypercorn": "hypercorn",
    "qrcode": "qrcode",
    "Pillow": "PIL",
    "dacite": "dacite",
    "psutil": "psutil",
    "aiohttp": "aiohttp",
    "aiosqlite": "aiosqlite",
    "argon2-cffi": "argon2",
    "discord.py": "discord",
    "redis": "redis",
    "python-minifier": "python_minifier",
    "sqlglot": "sqlglot",
    "mypy": "mypy",
}


def missing_dependencies() -> list[str]:
    """Find unavailable top-level modules without importing their packages."""
    missing: list[str] = []
    for distribution, module in _DEPENDENCIES.items():
        try:
            spec = find_spec(module)
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            missing.append(f"{distribution} ({module})")
    return missing
