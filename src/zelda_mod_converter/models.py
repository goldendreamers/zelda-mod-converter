"""Data models for mod inspection and conversion reports."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class Game(str, Enum):
    BOTW = "botw"
    TOTK = "totk"
    UNKNOWN = "unknown"


class Platform(str, Enum):
    SWITCH = "switch"
    WIIU = "wiiu"
    UNKNOWN = "unknown"


class Endianness(str, Enum):
    LITTLE = "little"
    BIG = "big"
    UNKNOWN = "unknown"


class FileCategory(str, Enum):
    STRUCTURED_DATA = "structured_data"
    CONTAINER = "container"
    BINARY_ASSET = "binary_asset"
    CODE_PATCH = "code_patch"
    METADATA = "metadata"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class FileEntry:
    """Single inspected file inside a mod package."""

    rel_path: str
    size_bytes: int
    category: FileCategory
    format_hint: str
    endianness: Endianness = Endianness.UNKNOWN
    compressed: str | None = None
    convertible: bool = True
    notes: str = ""


@dataclass(slots=True)
class ModReport:
    """Summary of an unpacked and classified mod."""

    source_path: str
    package_kind: str
    detected_game: Game
    detected_platform: Platform
    total_files: int
    total_bytes: int
    counts_by_category: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    has_code_patches: bool = False
    is_data_convertible: bool = True
    files: list[FileEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize report into plain JSON-compatible primitives."""
        return asdict(self)
