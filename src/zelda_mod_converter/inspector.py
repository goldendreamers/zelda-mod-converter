"""High-level mod inspection pipeline."""

from __future__ import annotations

import tempfile
from collections import Counter
from pathlib import Path

from .classifier import classify_file, detect_game_and_platform
from .models import FileEntry, ModReport
from .unpacker import stage_mod, unwrap_nested_archive


def inspect_mod(source_path: Path) -> ModReport:
    """Unpack (if needed) and classify all files inside a mod."""
    with tempfile.TemporaryDirectory(prefix="zmc_stage_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        staged = stage_mod(source_path, tmp_path / "outer")
        nested = unwrap_nested_archive(staged)
        if nested is not None:
            staged = stage_mod(nested, tmp_path / "inner")
        try:
            entries: list[FileEntry] = []
            for path in sorted(staged.root.rglob("*")):
                if not path.is_file():
                    continue
                rel_path = path.relative_to(staged.root).as_posix()
                entries.append(classify_file(path, rel_path))
            game, platform = detect_game_and_platform(entries, staged_root=staged.root)
        finally:
            staged.cleanup()

    counts = Counter(entry.category.value for entry in entries)
    total_bytes = sum(entry.size_bytes for entry in entries)

    code_files = [e.rel_path for e in entries if e.category.value == "code_patch"]
    warnings: list[str] = []
    if code_files:
        warnings.append(
            f"Found {len(code_files)} executable/code patch file(s) ({', '.join(code_files[:5])}). "
            "Code patches cannot be auto-converted across Wii U <-> Switch and are fragile across game versions."
        )
    if not entries:
        warnings.append("No files were found inside the mod path.")

    has_data = any(
        e.category.value in {"structured_data", "container", "binary_asset"}
        for e in entries
    )
    return ModReport(
        source_path=str(source_path),
        package_kind=staged.package_kind,
        detected_game=game,
        detected_platform=platform,
        total_files=len(entries),
        total_bytes=total_bytes,
        counts_by_category=dict(sorted(counts.items())),
        warnings=warnings,
        has_code_patches=bool(code_files),
        is_data_convertible=has_data,
        files=entries,
    )
