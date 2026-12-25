"""TotK Zstandard dictionary (ZsDic.pack.zs) and ResourceSizeTable (RESTBL) utilities."""

from __future__ import annotations

import binascii
import struct
from pathlib import Path

import oead
import zstandard

RESTBL_MAGIC = b"RESTBL"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_AUTO_DICT = object()


class TotkZstdContext:
    """Loads TotK Pack/ZsDic.pack.zs dictionaries for dict-aware .zs compression/decompression."""

    def __init__(self, dump_romfs: Path | None = None) -> None:
        self._dicts: dict[str, zstandard.ZstdCompressionDict] = {}
        self._plain_dctx = zstandard.ZstdDecompressor()
        self._plain_cctx = zstandard.ZstdCompressor(level=10)
        if dump_romfs is not None:
            zsdic_path = dump_romfs / "Pack" / "ZsDic.pack.zs"
            if zsdic_path.is_file():
                try:
                    raw_sarc = self._plain_dctx.decompress(zsdic_path.read_bytes())
                    sarc = oead.Sarc(raw_sarc)
                    for f in sarc.get_files():
                        self._dicts[f.name] = zstandard.ZstdCompressionDict(bytes(f.data))
                except Exception:
                    pass

    def has_dicts(self) -> bool:
        return bool(self._dicts)

    def _pick_dict_name(self, rel_path: str) -> str | None:
        low = rel_path.lower()
        if low.endswith(".rsizetable.zs") or low.endswith("zsdic.pack.zs"):
            return None
        if low.endswith(".pack.zs"):
            return "pack.zsdic"
        if low.endswith(".bcett.byml.zs"):
            return "bcett.byml.zsdic"
        return "zs.zsdic"

    def decompress(self, data: bytes, rel_path: str = "") -> tuple[bytes, str | None]:
        """Decompress a TotK .zs payload, returning (raw_bytes, dict_name_used_or_None)."""
        if not data.startswith(ZSTD_MAGIC):
            return data, None

        preferred = self._pick_dict_name(rel_path)
        order: list[str | None] = []
        if preferred in self._dicts:
            order.append(preferred)
        order.append(None)
        for name in ("zs.zsdic", "pack.zsdic", "bcett.byml.zsdic"):
            if name in self._dicts and name not in order:
                order.append(name)

        last_err: Exception | None = None
        for dname in order:
            try:
                if dname is None:
                    return self._plain_dctx.decompress(data), None
                dctx = zstandard.ZstdDecompressor(dict_data=self._dicts[dname])
                return dctx.decompress(data), dname
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"Failed to decompress TotK Zstd file '{rel_path}': {last_err}")

    def compress(
        self, data: bytes, rel_path: str = "", dict_name: str | None | object = _AUTO_DICT
    ) -> bytes:
        """Compress a TotK payload using the matching ZsDic (or plain Zstd if None/unavailable)."""
        if dict_name is None:
            return self._plain_cctx.compress(data)
        chosen = (
            dict_name
            if isinstance(dict_name, str) and dict_name in self._dicts
            else self._pick_dict_name(rel_path)
        )
        if chosen and chosen in self._dicts:
            cctx = zstandard.ZstdCompressor(level=10, dict_data=self._dicts[chosen])
            return cctx.compress(data)
        return self._plain_cctx.compress(data)


class RestblTable:
    """Parser and writer for TotK RESTBL (ResourceSizeTable.Product.<ver>.rsizetable)."""

    def __init__(self, buf: bytes | None = None) -> None:
        self.version: int = 1
        self.string_block_size: int = 0xA0
        self.crc32_map: dict[int, int] = {}
        self.name_map: dict[str, int] = {}
        if buf is not None:
            self._parse(buf)

    def _parse(self, buf: bytes) -> None:
        if len(buf) < 22 or buf[:6] != RESTBL_MAGIC:
            raise ValueError("Invalid RESTBL header")
        self.version, self.string_block_size, crc_count, name_count = struct.unpack_from(
            "<IIII", buf, 6
        )
        pos = 22
        for _ in range(crc_count):
            crc, size = struct.unpack_from("<II", buf, pos)
            self.crc32_map[crc] = size
            pos += 8
        for _ in range(name_count):
            raw_name = buf[pos : pos + self.string_block_size]
            name = raw_name.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            size = struct.unpack_from("<I", buf, pos + self.string_block_size)[0]
            self.name_map[name] = size
            pos += self.string_block_size + 4

    def get_size(self, canonical_path: str) -> int:
        if canonical_path in self.name_map:
            return self.name_map[canonical_path]
        crc = binascii.crc32(canonical_path.encode("utf-8")) & 0xFFFFFFFF
        return self.crc32_map.get(crc, 0)

    def set_size(self, canonical_path: str, size: int) -> None:
        if canonical_path in self.name_map:
            self.name_map[canonical_path] = size
            return
        crc = binascii.crc32(canonical_path.encode("utf-8")) & 0xFFFFFFFF
        self.crc32_map[crc] = size

    def merge_floor(self, other: RestblTable) -> None:
        """Merge entries from `other` taking max(self, other)."""
        for crc, sz in other.crc32_map.items():
            if sz > self.crc32_map.get(crc, 0):
                self.crc32_map[crc] = sz
        for name, sz in other.name_map.items():
            if sz > self.name_map.get(name, 0):
                self.name_map[name] = sz

    def to_bytes(self) -> bytes:
        out = bytearray()
        out.extend(RESTBL_MAGIC)
        out.extend(
            struct.pack(
                "<IIII",
                self.version,
                self.string_block_size,
                len(self.crc32_map),
                len(self.name_map),
            )
        )
        for crc, size in sorted(self.crc32_map.items()):
            out.extend(struct.pack("<II", crc, size))
        for name, size in sorted(self.name_map.items()):
            encoded = name.encode("utf-8")[: self.string_block_size - 1]
            padded = encoded + b"\x00" * (self.string_block_size - len(encoded))
            out.extend(padded)
            out.extend(struct.pack("<I", size))
        return bytes(out)


def version_to_totk_code(version: str) -> str:
    """Convert '1.2.1' -> '121', '1.0.0' -> '100'."""
    digits = "".join(ch for ch in version if ch.isdigit())
    return digits or "100"


def _estimate_totk_resource_size(uncomp_size: int, canonical_path: str) -> int:
    """Conservative Switch TotK RESTBL allocation estimate."""
    low = canonical_path.lower()
    if low.endswith(".bfres") or low.endswith(".bntx"):
        pad = 0x20000
    elif low.endswith(".pack") or low.endswith(".sarc"):
        pad = 0x10000
    else:
        pad = 0x4000
    return ((uncomp_size + pad + 31) // 32) * 32


def rebuild_totk_restbl(
    mod_romfs_dir: Path,
    dst_dump_romfs: Path,
    target_version: str,
    zctx: TotkZstdContext,
) -> int:
    """Rebuild TotK ResourceSizeTable.Product.<ver>.rsizetable.zs on top of vanilla floor."""
    ver_code = version_to_totk_code(target_version)
    res_dir = dst_dump_romfs / "System" / "Resource"
    base_candidates = [res_dir / f"ResourceSizeTable.Product.{ver_code}.rsizetable.zs"]
    if res_dir.is_dir():
        base_candidates.extend(sorted(res_dir.glob("ResourceSizeTable.Product.*.rsizetable.zs")))
    base_path = next((p for p in base_candidates if p.is_file()), None)
    if base_path is None:
        return 0

    base_raw, _ = zctx.decompress(base_path.read_bytes(), base_path.name)
    table = RestblTable(base_raw)

    # Merge any existing RESTBL shipped inside the mod (even if from an older version)
    had_mod_restbl = False
    mod_res_dir = mod_romfs_dir / "System" / "Resource"
    if mod_res_dir.is_dir():
        for existing in list(mod_res_dir.glob("ResourceSizeTable.Product.*.rsizetable*")):
            had_mod_restbl = True
            try:
                raw_ex, _ = zctx.decompress(existing.read_bytes(), existing.name)
                table.merge_floor(RestblTable(raw_ex))
            except Exception:
                pass
            existing.unlink(missing_ok=True)

    updated = 0
    for out_file in mod_romfs_dir.rglob("*"):
        if not out_file.is_file():
            continue
        rel = out_file.relative_to(mod_romfs_dir).as_posix()
        if rel.startswith("System/Resource/ResourceSizeTable."):
            continue
        raw = out_file.read_bytes()
        if rel.endswith(".zs"):
            canon = rel[:-3]
            try:
                dec, _ = zctx.decompress(raw, rel)
                uncomp_len = len(dec)
            except Exception:
                uncomp_len = len(raw) * 3
        else:
            canon = rel
            uncomp_len = len(raw)

        needed = _estimate_totk_resource_size(uncomp_len, canon)
        if needed > table.get_size(canon):
            table.set_size(canon, needed)
            updated += 1

    if updated > 0 or had_mod_restbl:
        out_path = mod_romfs_dir / "System" / "Resource" / f"ResourceSizeTable.Product.{ver_code}.rsizetable.zs"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(zctx.compress(table.to_bytes(), out_path.name, dict_name=None))
    return updated
