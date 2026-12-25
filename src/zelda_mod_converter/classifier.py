"""File and mod-level classification using headers, extensions, and paths."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import oead

from .models import Endianness, FileCategory, FileEntry, Game, Platform

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
YAZ0_MAGIC = b"Yaz0"
MAX_YAZ0_PEEK_BYTES = 4 * 1024 * 1024

CODE_EXTENSIONS = {".ips", ".pchtxt", ".elf", ".rpx", ".nro", ".nso", ".asm"}
CODE_FILENAMES = {"patches.txt", "main.npdm", "rtld", "main"}
METADATA_FILENAMES = {"info.json", "manifest.json", "rules.txt", "readme.txt", "readme.md"}

# Maps lowercase file suffix -> (FileCategory, format_hint, platform_hint)
EXTENSION_HINTS: dict[str, tuple[FileCategory, str, Platform]] = {
    ".byml": (FileCategory.STRUCTURED_DATA, "byml", Platform.UNKNOWN),
    ".bgyml": (FileCategory.STRUCTURED_DATA, "byml", Platform.UNKNOWN),
    ".sbyml": (FileCategory.STRUCTURED_DATA, "byml", Platform.UNKNOWN),
    ".aamp": (FileCategory.STRUCTURED_DATA, "aamp", Platform.UNKNOWN),
    ".baamp": (FileCategory.STRUCTURED_DATA, "aamp", Platform.UNKNOWN),
    ".msbt": (FileCategory.STRUCTURED_DATA, "msbt", Platform.UNKNOWN),
    ".rsizetable": (FileCategory.STRUCTURED_DATA, "rstb", Platform.UNKNOWN),
    ".srsizetable": (FileCategory.STRUCTURED_DATA, "rstb", Platform.UNKNOWN),
    ".sarc": (FileCategory.CONTAINER, "sarc", Platform.UNKNOWN),
    ".ssarc": (FileCategory.CONTAINER, "sarc", Platform.UNKNOWN),
    ".pack": (FileCategory.CONTAINER, "sarc_pack", Platform.UNKNOWN),
    ".sbactorpack": (FileCategory.CONTAINER, "actor_pack", Platform.UNKNOWN),
    ".sbeventpack": (FileCategory.CONTAINER, "event_pack", Platform.UNKNOWN),
    ".sblarc": (FileCategory.CONTAINER, "layout_arc", Platform.UNKNOWN),
    ".bfres": (FileCategory.BINARY_ASSET, "bfres", Platform.UNKNOWN),
    ".sbfres": (FileCategory.BINARY_ASSET, "bfres", Platform.UNKNOWN),
    ".bntx": (FileCategory.BINARY_ASSET, "bntx_texture", Platform.SWITCH),
    ".gtx": (FileCategory.BINARY_ASSET, "gtx_texture", Platform.WIIU),
    ".bfstm": (FileCategory.BINARY_ASSET, "bfstm_audio", Platform.UNKNOWN),
    ".bars": (FileCategory.BINARY_ASSET, "bars_audio", Platform.UNKNOWN),
    ".json": (FileCategory.METADATA, "json", Platform.UNKNOWN),
    ".yml": (FileCategory.METADATA, "yaml", Platform.UNKNOWN),
    ".yaml": (FileCategory.METADATA, "yaml", Platform.UNKNOWN),
    ".txt": (FileCategory.METADATA, "text", Platform.UNKNOWN),
}


def _strip_compression_suffix(rel_path: str) -> tuple[str, str | None]:
    """Strip .zs suffix if present and return base path + compression hint."""
    lower = rel_path.lower()
    if lower.endswith(".zs"):
        return rel_path[:-3], "zstd"
    return rel_path, None


def _endian_from_bom(bom: bytes) -> Endianness:
    if bom == b"\xfe\xff":
        return Endianness.BIG
    if bom == b"\xff\xfe":
        return Endianness.LITTLE
    return Endianness.UNKNOWN


def _detect_binary_header(data: bytes) -> tuple[str | None, Endianness, Platform]:
    """Inspect uncompressed Nintendo binary headers for format and endianness."""
    if len(data) < 4:
        return None, Endianness.UNKNOWN, Platform.UNKNOWN

    magic4 = data[:4]
    if magic4 == b"SARC" and len(data) >= 8:
        endian = _endian_from_bom(data[6:8])
        plat = Platform.WIIU if endian == Endianness.BIG else Platform.SWITCH if endian == Endianness.LITTLE else Platform.UNKNOWN
        return "sarc", endian, plat

    if data[:2] == b"YB":
        return "byml", Endianness.LITTLE, Platform.SWITCH
    if data[:2] == b"BY":
        return "byml", Endianness.BIG, Platform.WIIU

    if magic4 == b"AAMP" and len(data) >= 8:
        le_ver = int.from_bytes(data[4:8], "little")
        be_ver = int.from_bytes(data[4:8], "big")
        if le_ver <= 16 < be_ver:
            return "aamp", Endianness.LITTLE, Platform.SWITCH
        if be_ver <= 16 < le_ver:
            return "aamp", Endianness.BIG, Platform.WIIU
        return "aamp", Endianness.UNKNOWN, Platform.UNKNOWN

    if magic4 == b"RSTB" and len(data) >= 12:
        le_crc = int.from_bytes(data[4:8], "little")
        le_name = int.from_bytes(data[8:12], "little")
        be_crc = int.from_bytes(data[4:8], "big")
        be_name = int.from_bytes(data[8:12], "big")
        le_ok = le_crc < 500_000 and le_name < 10_000
        be_ok = be_crc < 500_000 and be_name < 10_000
        if le_ok and not be_ok:
            return "rstb", Endianness.LITTLE, Platform.SWITCH
        if be_ok and not le_ok:
            return "rstb", Endianness.BIG, Platform.WIIU
        return "rstb", Endianness.UNKNOWN, Platform.UNKNOWN

    if magic4 == b"BNTX":
        return "bntx_texture", Endianness.LITTLE, Platform.SWITCH
    if magic4 == b"Gfx2":
        return "gtx_texture", Endianness.BIG, Platform.WIIU
    if data[:8] == b"FRES    ":
        return "bfres", Endianness.LITTLE, Platform.SWITCH
    if magic4 == b"FRES":
        return "bfres", Endianness.BIG, Platform.WIIU

    return None, Endianness.UNKNOWN, Platform.UNKNOWN


def _is_code_patch(rel_path: str) -> tuple[bool, str]:
    """Return True if path represents executable code or binary patch data."""
    parts = [p.lower() for p in Path(rel_path).parts]
    name = parts[-1] if parts else ""
    suffix = Path(name).suffix

    if "exefs" in parts or name.startswith("subsdk"):
        return True, "exefs executable/module (Switch ARM64)"
    if suffix in CODE_EXTENSIONS or name in CODE_FILENAMES:
        return True, f"executable/code patch ({suffix or name})"
    return False, ""


def classify_file(file_path: Path, rel_path: str) -> FileEntry:
    """Classify a single staged file using path, extension, and header bytes."""
    size_bytes = file_path.stat().st_size
    is_code, code_note = _is_code_patch(rel_path)
    if is_code:
        return FileEntry(
            rel_path=rel_path,
            size_bytes=size_bytes,
            category=FileCategory.CODE_PATCH,
            format_hint="code_patch",
            convertible=False,
            notes=code_note,
        )

    base_path, compressed = _strip_compression_suffix(rel_path)
    base_name = Path(base_path).name.lower()
    base_suffix = Path(base_path).suffix.lower()

    with file_path.open("rb") as fh:
        head = fh.read(64)

    if head.startswith(ZSTD_MAGIC):
        compressed = compressed or "zstd"
    elif head.startswith(YAZ0_MAGIC):
        compressed = "yaz0"
        if size_bytes <= MAX_YAZ0_PEEK_BYTES:
            try:
                head = bytes(oead.yaz0.decompress(file_path.read_bytes()))[:64]
            except Exception:
                pass

    hdr_fmt, hdr_endian, _ = _detect_binary_header(head)
    ext_cat, ext_fmt, _ = EXTENSION_HINTS.get(
        base_suffix, (FileCategory.UNKNOWN, base_suffix.lstrip(".") or "unknown", Platform.UNKNOWN)
    )

    if base_name in METADATA_FILENAMES:
        ext_cat = FileCategory.METADATA

    fmt = hdr_fmt or ext_fmt
    if ext_cat == FileCategory.UNKNOWN and hdr_fmt in {"byml", "aamp"}:
        ext_cat = FileCategory.STRUCTURED_DATA
    elif ext_cat == FileCategory.UNKNOWN and hdr_fmt == "sarc":
        ext_cat = FileCategory.CONTAINER
    elif ext_cat == FileCategory.UNKNOWN and hdr_fmt in {"bfres", "bntx_texture", "gtx_texture"}:
        ext_cat = FileCategory.BINARY_ASSET

    return FileEntry(
        rel_path=rel_path,
        size_bytes=size_bytes,
        category=ext_cat,
        format_hint=fmt,
        endianness=hdr_endian,
        compressed=compressed,
        convertible=True,
    )


def detect_game_and_platform(
    entries: list[FileEntry],
    staged_root: Path | None = None,
) -> tuple[Game, Platform]:
    """Infer likely target game and platform from inspected file entries."""
    # Check for UKMM BotW package metadata (meta.yml + manifest.yml).
    # UKMM compresses entries with Zstandard without a .zs suffix, which must not
    # be misclassified as TotK.
    if staged_root is not None:
        meta_path = staged_root / "meta.yml"
        manifest_path = staged_root / "manifest.yml"
        if meta_path.is_file() and manifest_path.is_file():
            plat = Platform.UNKNOWN
            try:
                text = meta_path.read_text(encoding="utf-8", errors="replace")
                for line in text.splitlines():
                    low = line.strip().lower()
                    if low.startswith("platform:"):
                        if "wii u" in low or "wiiu" in low:
                            plat = Platform.WIIU
                        elif "switch" in low or "nx" in low:
                            plat = Platform.SWITCH
                        break
            except Exception:
                pass
            return Game.BOTW, plat

        # Check for BCML BotW .bnp metadata (info.json + logs/), including log-only
        # patch BNPs (e.g. actorinfo.yml + deepmerge.aamp with no loose romfs/content files).
        info_path = staged_root / "info.json"
        if info_path.is_file() and (staged_root / "logs").is_dir():
            plat = Platform.UNKNOWN
            try:
                import json as _json

                info_data = _json.loads(info_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(info_data, dict):
                    raw_plat = str(info_data.get("platform", "")).strip().lower()
                    if raw_plat in {"switch", "nx"}:
                        plat = Platform.SWITCH
                    elif raw_plat in {"wiiu", "wii u", "cemu"}:
                        plat = Platform.WIIU
            except Exception:
                pass
            if plat != Platform.UNKNOWN:
                return Game.BOTW, plat

    game_votes: Counter[Game] = Counter()
    plat_votes: Counter[Platform] = Counter()

    for entry in entries:
        lower = entry.rel_path.lower()
        parts = set(Path(lower).parts)

        if lower.endswith(".zs") or "rsdb" in parts:
            game_votes[Game.TOTK] += 3
            plat_votes[Platform.SWITCH] += 2
        if ".bgyml" in lower:
            game_votes[Game.TOTK] += 2
        if (
            entry.compressed == "yaz0"
            or ".sbactorpack" in lower
            or ".bactorpack" in lower
            or ".sbfres" in lower
            or ".bitemico" in lower
            or ".sbitemico" in lower
        ):
            game_votes[Game.BOTW] += 2

        if "romfs" in parts or "exefs" in parts:
            plat_votes[Platform.SWITCH] += 3
        if "content" in parts or "aoc" in parts or "rules.txt" in parts or "patches.txt" in parts:
            plat_votes[Platform.WIIU] += 3
            game_votes[Game.BOTW] += 1

        if entry.endianness == Endianness.LITTLE:
            plat_votes[Platform.SWITCH] += 2
        elif entry.endianness == Endianness.BIG:
            plat_votes[Platform.WIIU] += 2

        if entry.format_hint == "bntx_texture":
            plat_votes[Platform.SWITCH] += 2
        elif entry.format_hint == "gtx_texture":
            plat_votes[Platform.WIIU] += 2

    game = game_votes.most_common(1)[0][0] if game_votes else Game.UNKNOWN
    platform = plat_votes.most_common(1)[0][0] if plat_votes else Platform.UNKNOWN
    if game == Game.TOTK:
        platform = Platform.SWITCH
    return game, platform
