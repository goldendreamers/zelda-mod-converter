"""Pure-Python Nintendo NW4F MSBT (MsgStdBn) and BotW Ecosystem (.sbeco) endianness converters.

Converts Wii U (Big-Endian) <-> Switch (Little-Endian) MSBT message archives
(preserving 100% of custom modded dialogue, labels, ATR1 attributes, and BotW
0x000E control tags) and .sbeco ecosystem tables without external binaries.
"""

from __future__ import annotations

import struct

MSBT_MAGIC = b"MsgStdBn"
BECO_MAGIC_BE = b"\x00\x11\x22\x33"
BECO_MAGIC_LE = b"\x33\x22\x11\x00"


def _swap_u16_span(src: bytes, start: int, end: int, src_bom: str, dst_bom: str) -> bytes:
    out = bytearray(src[start:end])
    limit = len(out) - (len(out) % 2)
    for o in range(0, limit, 2):
        val = struct.unpack_from(src_bom + "H", out, o)[0]
        struct.pack_into(dst_bom + "H", out, o, val)
    return bytes(out)


def _convert_botw_tag_payload(
    group: int,
    tag_type: int,
    payload: bytes,
    src_bom: str,
    dst_bom: str,
) -> bytes:
    """Convert a BotW MSBT 0x000E control tag parameter payload between endiannesses."""
    plen = len(payload)
    if plen == 0:
        return payload

    # Group 0 (System): (0,0) Ruby (u16 span, u16 len, UTF-16), (0,1..3) u16
    if group == 0:
        return _swap_u16_span(payload, 0, plen, src_bom, dst_bom)

    # Group 1 (BotW UI / Delays / Choices / Icons)
    if group == 1:
        if tag_type in (0, 1, 2, 3) and plen == 4:
            # Delay / AutoAdvance / Speed: single u32 / f32
            val = struct.unpack_from(src_bom + "I", payload, 0)[0]
            return struct.pack(dst_bom + "I", val)
        if tag_type in (4, 5, 6, 8, 9, 10) and plen >= 2:
            # Choice tags & (1,10): sequence of u16 / UTF-16 values + 2 trailing raw u8 bytes
            return _swap_u16_span(payload, 0, plen - 2, src_bom, dst_bom) + payload[plen - 2 :]
        if tag_type == 7:
            # Icon: raw bytes (u8 icon_id, u8 pad)
            return payload
        return _swap_u16_span(payload, 0, plen, src_bom, dst_bom)

    # Group 2 (Variables): u16 byte_len + UTF-16 name (+ optional u16)
    if group == 2:
        return _swap_u16_span(payload, 0, plen, src_bom, dst_bom)

    # Group 3 (Sound / Sound2): raw bytes (u8, u8)
    if group == 3:
        return payload

    # Group 4 (Animation): (4,1) is raw bytes; (4,0)/(4,2) are u16 byte_len + UTF-16 name
    if group == 4:
        if tag_type == 1:
            return payload
        return _swap_u16_span(payload, 0, plen, src_bom, dst_bom)

    # Group 201 (EU grammar/gender/article/plural tags):
    # (201, 0) stores raw u8 grammatical flags; other types store u16 lengths + UTF-16 strings
    if group == 201:
        if tag_type == 0 or plen < 2:
            return payload
        return _swap_u16_span(payload, 0, plen, src_bom, dst_bom)

    # Conservative fallback for unknown tags: swap u16s if even length
    if plen % 2 == 0:
        return _swap_u16_span(payload, 0, plen, src_bom, dst_bom)
    return payload


def _convert_lbl1(body: bytes, src_bom: str, dst_bom: str) -> bytes:
    if len(body) < 4:
        return body
    out = bytearray(body)
    num_buckets = struct.unpack_from(src_bom + "I", body, 0)[0]
    struct.pack_into(dst_bom + "I", out, 0, num_buckets)
    for bi in range(num_buckets):
        bo = 4 + bi * 8
        if bo + 8 > len(body):
            break
        cnt, off = struct.unpack_from(src_bom + "II", body, bo)
        struct.pack_into(dst_bom + "II", out, bo, cnt, off)
        p = off
        for _ in range(cnt):
            if p >= len(body):
                break
            slen = body[p]
            idx_off = p + 1 + slen
            if idx_off + 4 > len(body):
                break
            idx = struct.unpack_from(src_bom + "I", body, idx_off)[0]
            struct.pack_into(dst_bom + "I", out, idx_off, idx)
            p = idx_off + 4
    return bytes(out)


def _convert_atr1(body: bytes, src_bom: str, dst_bom: str) -> bytes:
    if len(body) < 8:
        return body
    out = bytearray(body)
    count, attr_size = struct.unpack_from(src_bom + "II", body, 0)
    struct.pack_into(dst_bom + "II", out, 0, count, attr_size)
    table_end = 8 + count * attr_size
    if attr_size == 4 and table_end <= len(body):
        for i in range(count):
            o = 8 + i * 4
            val = struct.unpack_from(src_bom + "I", body, o)[0]
            struct.pack_into(dst_bom + "I", out, o, val)
        if table_end < len(body):
            # BotW ATR1 stores UTF-16 speaker/attribute strings after the u32 offset table
            out[table_end:] = _swap_u16_span(body, table_end, len(body), src_bom, dst_bom)
    elif attr_size == 2 and table_end <= len(body):
        out[8:table_end] = _swap_u16_span(body, 8, table_end, src_bom, dst_bom)
    return bytes(out)


def _convert_txt2(body: bytes, src_bom: str, dst_bom: str, encoding: int) -> bytes:
    if len(body) < 4:
        return body
    out = bytearray(body)
    count = struct.unpack_from(src_bom + "I", body, 0)[0]
    struct.pack_into(dst_bom + "I", out, 0, count)
    offsets: list[int] = []
    for i in range(count):
        o = 4 + i * 4
        if o + 4 > len(body):
            break
        off = struct.unpack_from(src_bom + "I", body, o)[0]
        offsets.append(off)
        struct.pack_into(dst_bom + "I", out, o, off)

    if encoding != 1:  # UTF-8 doesn't need UTF-16 byte swapping
        return bytes(out)

    for i, start in enumerate(offsets):
        end = offsets[i + 1] if i + 1 < len(offsets) else len(body)
        if start < 0 or end > len(body) or start >= end:
            continue
        p = start
        while p + 2 <= end:
            ch = struct.unpack_from(src_bom + "H", body, p)[0]
            struct.pack_into(dst_bom + "H", out, p, ch)
            if ch == 0x0000:
                p += 2
                break
            if ch == 0x000E and p + 8 <= end:
                grp, typ, plen = struct.unpack_from(src_bom + "HHH", body, p + 2)
                struct.pack_into(dst_bom + "HHH", out, p + 2, grp, typ, plen)
                pay_start = p + 8
                pay_end = min(pay_start + plen, end)
                if pay_end > pay_start:
                    out[pay_start:pay_end] = _convert_botw_tag_payload(
                        grp, typ, body[pay_start:pay_end], src_bom, dst_bom
                    )
                p = pay_end
            elif ch == 0x000F and p + 6 <= end:
                grp, typ = struct.unpack_from(src_bom + "HH", body, p + 2)
                struct.pack_into(dst_bom + "HH", out, p + 2, grp, typ)
                p += 6
            else:
                p += 2
    return bytes(out)


def convert_msbt_bytes(raw: bytes, dst_big_endian: bool) -> bytes:
    """Convert an NW4F MSBT (MsgStdBn) file between Big-Endian (Wii U) and Little-Endian (Switch)."""
    if len(raw) < 32 or raw[:8] != MSBT_MAGIC:
        return raw
    src_is_be = raw[8:10] == b"\xfe\xff"
    src_is_le = raw[8:10] == b"\xff\xfe"
    if not (src_is_be or src_is_le) or src_is_be == dst_big_endian:
        return raw

    src_bom = ">" if src_is_be else "<"
    dst_bom = ">" if dst_big_endian else "<"

    out = bytearray(raw)
    out[8:10] = b"\xfe\xff" if dst_big_endian else b"\xff\xfe"
    encoding = raw[12]
    sec_count = struct.unpack_from(src_bom + "H", raw, 14)[0]
    file_size = struct.unpack_from(src_bom + "I", raw, 18)[0]
    struct.pack_into(dst_bom + "H", out, 14, sec_count)
    struct.pack_into(dst_bom + "I", out, 18, file_size)

    pos = 0x20
    for _ in range(sec_count):
        if pos + 16 > len(raw):
            break
        magic = raw[pos : pos + 4]
        sec_size = struct.unpack_from(src_bom + "I", raw, pos + 4)[0]
        struct.pack_into(dst_bom + "I", out, pos + 4, sec_size)
        body_start = pos + 16
        body_end = min(body_start + sec_size, len(raw))
        body = raw[body_start:body_end]

        if magic == b"LBL1":
            out[body_start:body_end] = _convert_lbl1(body, src_bom, dst_bom)
        elif magic == b"ATR1":
            out[body_start:body_end] = _convert_atr1(body, src_bom, dst_bom)
        elif magic == b"TXT2":
            out[body_start:body_end] = _convert_txt2(body, src_bom, dst_bom, encoding)
        elif magic == b"ATO1" and len(body) % 4 == 0:
            for o in range(0, len(body), 4):
                val = struct.unpack_from(src_bom + "I", body, o)[0]
                struct.pack_into(dst_bom + "I", out, body_start + o, val)

        pos = body_start + ((sec_size + 15) & ~15)

    return bytes(out)


def convert_beco_bytes(raw: bytes, dst_big_endian: bool) -> bytes:
    """Convert a BotW Ecosystem (.sbeco) binary between Wii U BE (0x00112233) and Switch LE (0x33221100)."""
    if len(raw) < 16:
        return raw
    src_is_be = raw[:4] == BECO_MAGIC_BE
    src_is_le = raw[:4] == BECO_MAGIC_LE
    if not (src_is_be or src_is_le) or src_is_be == dst_big_endian:
        return raw

    src_bom = ">" if src_is_be else "<"
    dst_bom = ">" if dst_big_endian else "<"
    num_rows = struct.unpack_from(src_bom + "I", raw, 4)[0]
    row_tbl_end = 16 + num_rows * 4
    if row_tbl_end > len(raw):
        return raw

    out = bytearray(len(raw))
    # Header (4 u32s) + num_rows u32 row offsets
    for o in range(0, row_tbl_end, 4):
        val = struct.unpack_from(src_bom + "I", raw, o)[0]
        struct.pack_into(dst_bom + "I", out, o, val)
    # RLE row data: sequence of u16 values
    tail_end = len(raw) - ((len(raw) - row_tbl_end) % 2)
    for o in range(row_tbl_end, tail_end, 2):
        val = struct.unpack_from(src_bom + "H", raw, o)[0]
        struct.pack_into(dst_bom + "H", out, o, val)
    if tail_end < len(raw):
        out[tail_end:] = raw[tail_end:]
    return bytes(out)


def detect_animal_unit_speed_be(raw: bytes) -> bool | None:
    """Return True if AnimalUnitSpeed.bin is Big-Endian, False if Little-Endian, None if unknown.

    Layout: u32 pair_count (24 in BotW), followed by N records of
    (u32 actor_name_crc32, f32[2 * pair_count]) — strictly 32-bit words.
    """
    if len(raw) < 4 or len(raw) % 4 != 0:
        return None
    n_words = len(raw) // 4
    be_cnt = struct.unpack_from(">I", raw, 0)[0]
    le_cnt = struct.unpack_from("<I", raw, 0)[0]
    be_valid = 1 <= be_cnt <= 1024 and (n_words - 1) % (1 + 2 * be_cnt) == 0
    le_valid = 1 <= le_cnt <= 1024 and (n_words - 1) % (1 + 2 * le_cnt) == 0
    if be_valid and not le_valid:
        return True
    if le_valid and not be_valid:
        return False
    return None


def convert_animal_unit_speed_bytes(raw: bytes, dst_big_endian: bool) -> bytes:
    """Convert BotW AnimationDrivenSpeed/AnimalUnitSpeed.bin endianness."""
    src_be = detect_animal_unit_speed_be(raw)
    if src_be is None or src_be == dst_big_endian:
        return raw
    return b"".join(raw[i : i + 4][::-1] for i in range(0, len(raw), 4))
