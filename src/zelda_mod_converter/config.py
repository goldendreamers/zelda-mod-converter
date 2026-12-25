"""Dump configuration loader and template generator."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

DEFAULT_TEMPLATE = """# Paths to legally dumped base game directories (read-only).
# Keep this file local; `dumps.toml` is gitignored.

[botw.switch."1.5.0"]
romfs = ""

[botw.switch."1.9.0"]
romfs = ""

[botw.wiiu."1.5.0"]
content = ""

[totk.switch."1.2.1"]
romfs = ""
"""


def load_dumps_config(config_path: Path) -> dict[str, Any]:
    """Load and validate a dumps.toml file."""
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    with config_path.open("rb") as fh:
        return tomllib.load(fh)


def write_default_config(output_path: Path, overwrite: bool = False) -> Path:
    """Write the default dumps.toml template to disk."""
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"Config already exists: {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(DEFAULT_TEMPLATE, encoding="utf-8")
    return output_path
