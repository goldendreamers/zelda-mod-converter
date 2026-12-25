"""Deterministic Wii U (BE) <-> Switch (LE) converters for Nintendo aal audio configs.

Handles:
- AACL (.baacl) — Audio Attenuation Curve Limit
- AROC (.baroc) — Audio Roll-Off Curve
- AATN (.baatn) — Audio Attenuation (header + u32/f32 body + ASCII string table)
- AGST (.bagst) — Audio Group Setting (TREE + GRP  + STRG sections)

Verified byte-for-byte (0 diffs across 221/221 files) against BotW Wii U / Switch 1.5.0.
"""

from __future__ import annotations

import struct

AUDIO_CFG_MAGICS = (b"AACL", b"AROC", b"AATN", b"AGST")


def is_audio_cfg(data: bytes) -> bool:
    return len(data) >= 8 and data[:4] in AUDIO_CFG_MAGICS


def is_audio_cfg_big_endian(data: bytes) -> bool | None:
    if not is_audio_cfg(data):
        return None
    bom = data[4:6]
    if bom == b"\xfe\xff":
        return True
    if bom == b"\xff\xfe":
        return False
    return None


def _swap_u32_range(src: bytes, start: int, end: int, src_ep: str, dst_ep: str) -> bytes:
    count = (end - start) // 4
    if count <= 0:
        return b""
    vals = struct.unpack_from(f"{src_ep}{count}I", src, start)
    out = struct.pack(f"{dst_ep}{count}I", *vals)
    rem = (end - start) % 4
    if rem:
        out += src[end - rem : end]
    return out


def convert_audio_cfg_bytes(data: bytes, dst_big_endian: bool) -> bytes:
    """Convert an AACL, AROC, AATN, or AGST binary to target endianness."""
    src_be = is_audio_cfg_big_endian(data)
    if src_be is None or src_be == dst_big_endian:
        return data

    src_ep = ">" if src_be else "<"
    dst_ep = ">" if dst_big_endian else "<"
    magic = data[:4]
    ver = struct.unpack_from(f"{src_ep}H", data, 6)[0]
    hdr_bom_ver = struct.pack(f"{dst_ep}HH", 0xFEFF, ver)

    if magic in (b"AACL", b"AROC"):
        return magic + hdr_bom_ver + _swap_u32_range(data, 8, len(data), src_ep, dst_ep)

    if magic == b"AATN":
        if len(data) < 12:
            raise ValueError(f"Truncated AATN binary (len={len(data)})")
        str_off = struct.unpack_from(f"{src_ep}I", data, 8)[0]
        if str_off < 8 or str_off > len(data):
            raise ValueError(f"Invalid AATN string table offset {str_off:#x} (len={len(data):#x})")
        return (
            magic
            + hdr_bom_ver
            + _swap_u32_range(data, 8, str_off, src_ep, dst_ep)
            + data[str_off:]
        )

    if magic == b"AGST":
        if len(data) < 24:
            raise ValueError(f"Truncated AGST binary (len={len(data)})")
        fsz, off_tree, off_grp, off_strg = struct.unpack_from(f"{src_ep}IIII", data, 8)
        if not (24 <= off_tree <= off_grp <= off_strg <= len(data)):
            raise ValueError(
                f"Invalid AGST section offsets ({off_tree:#x}, {off_grp:#x}, {off_strg:#x})"
            )
        out = bytearray()
        out += magic + hdr_bom_ver + struct.pack(f"{dst_ep}IIII", fsz, off_tree, off_grp, off_strg)
        if off_tree > 24:
            out += _swap_u32_range(data, 24, off_tree, src_ep, dst_ep)
        # TREE section: 4-byte tag + u32 fields
        out += data[off_tree : off_tree + 4]
        out += _swap_u32_range(data, off_tree + 4, off_grp, src_ep, dst_ep)
        # GRP  section: 4-byte tag + u32/f32 fields
        out += data[off_grp : off_grp + 4]
        out += _swap_u32_range(data, off_grp + 4, off_strg, src_ep, dst_ep)
        # STRG section: 4-byte tag + u32 size + raw null-terminated ASCII strings
        out += data[off_strg : off_strg + 4]
        if off_strg + 8 <= len(data):
            strg_sz = struct.unpack_from(f"{src_ep}I", data, off_strg + 4)[0]
            out += struct.pack(f"{dst_ep}I", strg_sz)
            out += data[off_strg + 8 :]
        else:
            out += data[off_strg + 4 :]
        return bytes(out)

    return data
