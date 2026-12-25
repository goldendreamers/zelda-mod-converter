"""Pure-Python lossless Nintendo MSBT (MsgStdBn) 3-way merger for BotW Switch mods."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Sequence

MSBT_MAGIC = b"MsgStdBn"
_PAD_BYTE = b"\xab"


@dataclass
class MsbtEntry:
    label: str
    text_raw: bytes
    attr_val: bytes | None = None


@dataclass
class MsbtFile:
    encoding: int
    version: int
    num_buckets: int
    has_atr1: bool
    atr_size: int
    atr_is_str_pool: bool
    entries: list[MsbtEntry] = field(default_factory=list)
    extra_sections: list[tuple[bytes, bytes]] = field(default_factory=list)


def is_msbt(data: bytes) -> bool:
    return len(data) >= 32 and data[:8] == MSBT_MAGIC


def _align16(n: int) -> int:
    return (n + 15) & ~15


def _msbt_label_hash(label_bytes: bytes, num_buckets: int) -> int:
    h = 0
    for b in label_bytes:
        h = (h * 0x492 + b) & 0xFFFFFFFF
    return h % num_buckets


def _read_utf16_z(buf: bytes, offset: int) -> bytes:
    """Read raw UTF-16 bytes from offset up to (not including) the 2-byte null terminator."""
    p = offset
    n = len(buf)
    while p + 1 < n and buf[p : p + 2] != b"\x00\x00":
        p += 2
    return buf[offset:p]


def _swap_utf16_pairs(raw: bytes) -> bytes:
    out = bytearray(raw)
    for i in range(0, len(out) - 1, 2):
        out[i], out[i + 1] = out[i + 1], out[i]
    return bytes(out)


def parse_msbt(data: bytes) -> MsbtFile:
    """Parse a Nintendo MSBT binary (LE or BE) into lossless label-keyed entries (normalized to UTF-16LE)."""
    if not is_msbt(data):
        raise ValueError("Not a valid MSBT file")

    bom_bytes = data[8:10]
    if bom_bytes == b"\xff\xfe":
        endian = "<"
        is_be = False
    elif bom_bytes == b"\xfe\xff":
        endian = ">"
        is_be = True
    else:
        raise ValueError(f"Unsupported MSBT BOM: {bom_bytes.hex()}")

    encoding = data[12]
    version = data[13]
    num_sections = struct.unpack_from(f"{endian}H", data, 14)[0]

    lbl1_body: bytes | None = None
    atr1_body: bytes | None = None
    txt2_body: bytes | None = None
    extra_sections: list[tuple[bytes, bytes]] = []

    pos = 32
    for _ in range(num_sections):
        if pos + 16 > len(data):
            raise ValueError("Truncated MSBT section header")
        sec_magic = data[pos : pos + 4]
        sec_size = struct.unpack_from(f"{endian}I", data, pos + 4)[0]
        body_start = pos + 16
        body_end = body_start + sec_size
        if body_end > len(data):
            raise ValueError(f"Truncated MSBT section {sec_magic!r}")
        body = data[body_start:body_end]
        if sec_magic == b"LBL1":
            lbl1_body = body
        elif sec_magic == b"ATR1":
            atr1_body = body
        elif sec_magic == b"TXT2":
            txt2_body = body
        else:
            extra_sections.append((sec_magic, body))
        pos = body_start + _align16(sec_size)

    if lbl1_body is None or txt2_body is None:
        raise ValueError("MSBT missing required LBL1 or TXT2 section")

    # Parse TXT2
    txt_count = struct.unpack_from(f"{endian}I", txt2_body, 0)[0]
    txt_offsets = list(struct.unpack_from(f"{endian}{txt_count}I", txt2_body, 4))
    # Build sorted unique boundary offsets so shared/out-of-order offsets slice cleanly
    sorted_unique_offs = sorted(set(txt_offsets) | {len(txt2_body)})
    next_off_map: dict[int, int] = {}
    for idx_u in range(len(sorted_unique_offs) - 1):
        next_off_map[sorted_unique_offs[idx_u]] = sorted_unique_offs[idx_u + 1]

    texts: list[bytes] = []
    for off in txt_offsets:
        end = next_off_map.get(off, len(txt2_body))
        raw_t = txt2_body[off:end]
        if is_be and encoding == 1:
            raw_t = _swap_utf16_pairs(raw_t)
        texts.append(raw_t)

    # Parse LBL1
    num_buckets = struct.unpack_from(f"{endian}I", lbl1_body, 0)[0]
    index_to_label: dict[int, str] = {}
    for b_idx in range(num_buckets):
        cnt, off = struct.unpack_from(f"{endian}II", lbl1_body, 4 + b_idx * 8)
        cur = off
        for _ in range(cnt):
            name_len = lbl1_body[cur]
            cur += 1
            label = lbl1_body[cur : cur + name_len].decode("utf-8", errors="surrogateescape")
            cur += name_len
            entry_idx = struct.unpack_from(f"{endian}I", lbl1_body, cur)[0]
            cur += 4
            index_to_label[entry_idx] = label

    # Parse ATR1 (optional)
    has_atr1 = atr1_body is not None
    atr_size = 0
    atr_is_str_pool = False
    attrs: list[bytes | None] = [None] * txt_count
    if atr1_body is not None and len(atr1_body) >= 8:
        atr_count, atr_size = struct.unpack_from(f"{endian}II", atr1_body, 0)
        table_end = 8 + atr_count * atr_size
        if atr_size == 4 and len(atr1_body) > table_end:
            # Verify all offsets point into string pool >= table_end
            offs = struct.unpack_from(f"{endian}{atr_count}I", atr1_body, 8)
            if all(table_end <= o < len(atr1_body) for o in offs):
                atr_is_str_pool = True
                for i in range(min(atr_count, txt_count)):
                    raw_s = _read_utf16_z(atr1_body, offs[i])
                    if is_be and encoding == 1:
                        raw_s = _swap_utf16_pairs(raw_s)
                    attrs[i] = raw_s
        if not atr_is_str_pool and atr_size > 0:
            for i in range(min(atr_count, txt_count)):
                start = 8 + i * atr_size
                raw_a = atr1_body[start : start + atr_size]
                if is_be and atr_size == 4:
                    raw_a = raw_a[::-1]
                attrs[i] = raw_a
        elif not atr_is_str_pool and atr_size == 0:
            for i in range(min(atr_count, txt_count)):
                attrs[i] = b""

    entries: list[MsbtEntry] = []
    for i in range(txt_count):
        lbl = index_to_label.get(i, f"__idx_{i}")
        entries.append(MsbtEntry(label=lbl, text_raw=texts[i], attr_val=attrs[i]))

    return MsbtFile(
        encoding=encoding,
        version=version,
        num_buckets=max(1, num_buckets),
        has_atr1=has_atr1,
        atr_size=atr_size,
        atr_is_str_pool=atr_is_str_pool,
        entries=entries,
        extra_sections=extra_sections,
    )


def _pack_section(magic: bytes, body: bytes) -> bytes:
    header = struct.pack("<4sI8s", magic, len(body), b"\x00" * 8)
    pad_len = _align16(len(body)) - len(body)
    return header + body + (_PAD_BYTE * pad_len)


def serialize_msbt(msbt: MsbtFile) -> bytes:
    """Serialize an MsbtFile to Switch little-endian MsgStdBn binary."""
    count = len(msbt.entries)
    num_buckets = max(1, msbt.num_buckets)

    # Build LBL1
    buckets: list[list[tuple[bytes, int]]] = [[] for _ in range(num_buckets)]
    for idx, entry in enumerate(msbt.entries):
        lbytes = entry.label.encode("utf-8", errors="surrogateescape")
        b_idx = _msbt_label_hash(lbytes, num_buckets)
        buckets[b_idx].append((lbytes, idx))

    header_size = 4 + num_buckets * 8
    lbl_header = bytearray(struct.pack("<I", num_buckets))
    lbl_data = bytearray()
    for bucket in buckets:
        lbl_header.extend(struct.pack("<II", len(bucket), header_size + len(lbl_data)))
        for lbytes, idx in bucket:
            lbl_data.append(len(lbytes))
            lbl_data.extend(lbytes)
            lbl_data.extend(struct.pack("<I", idx))
    lbl1_body = bytes(lbl_header + lbl_data)

    sections: list[tuple[bytes, bytes]] = [(b"LBL1", lbl1_body)]

    # Build ATR1 if present
    if msbt.has_atr1:
        if msbt.atr_is_str_pool:
            table_end = 8 + count * 4
            pool = bytearray()
            offs: list[int] = []
            for entry in msbt.entries:
                offs.append(table_end + len(pool))
                s = entry.attr_val if entry.attr_val is not None else b""
                pool.extend(s)
                pool.extend(b"\x00\x00")
            atr_hdr = struct.pack("<II", count, 4)
            atr_offs = struct.pack(f"<{count}I", *offs) if count else b""
            atr1_body = atr_hdr + atr_offs + bytes(pool)
        else:
            atr_hdr = struct.pack("<II", count, msbt.atr_size)
            chunks = bytearray(atr_hdr)
            if msbt.atr_size > 0:
                default_attr = b"\x00" * msbt.atr_size
                for entry in msbt.entries:
                    a = entry.attr_val if (entry.attr_val is not None and len(entry.attr_val) == msbt.atr_size) else default_attr
                    chunks.extend(a)
            atr1_body = bytes(chunks)
        sections.append((b"ATR1", atr1_body))

    for ex_magic, ex_body in msbt.extra_sections:
        sections.append((ex_magic, ex_body))

    # Build TXT2
    txt_table_size = 4 + count * 4
    txt_offs: list[int] = []
    txt_pool = bytearray()
    for entry in msbt.entries:
        txt_offs.append(txt_table_size + len(txt_pool))
        txt_pool.extend(entry.text_raw)
    txt2_body = struct.pack("<I", count) + (struct.pack(f"<{count}I", *txt_offs) if count else b"") + bytes(txt_pool)
    sections.append((b"TXT2", txt2_body))

    packed_secs = b"".join(_pack_section(m, b) for m, b in sections)
    total_size = 32 + len(packed_secs)
    file_hdr = struct.pack(
        "<8sHHBBHHI10s",
        MSBT_MAGIC,
        0xFEFF,
        0,
        msbt.encoding,
        msbt.version,
        len(sections),
        0,
        total_size,
        b"\x00" * 10,
    )
    return file_hdr + packed_secs


def merge_msbt_bytes(mod_blobs: Sequence[bytes], vanilla_blob: bytes | None) -> bytes:
    """3-way merge multiple MSBT binaries by label, preserving exact raw UTF-16LE bytes and attributes."""
    try:
        van = parse_msbt(vanilla_blob) if (vanilla_blob is not None and is_msbt(vanilla_blob)) else None
        mods: list[MsbtFile] = []
        for b in mod_blobs:
            if is_msbt(b):
                mods.append(parse_msbt(b))
        if not mods:
            return mod_blobs[-1]
    except Exception:
        return mod_blobs[-1]

    base_ref = van if van is not None else mods[0]
    van_map: dict[str, tuple[bytes, bytes | None]] = (
        {e.label: (e.text_raw, e.attr_val) for e in van.entries} if van is not None else {}
    )

    # Filter out semantically unchanged vanilla copies
    if van is not None:
        van_labels = set(van_map.keys())
        changed_mods = [
            m for m in mods if {e.label: (e.text_raw, e.attr_val) for e in m.entries} != van_map
        ]
        if not changed_mods:
            return vanilla_blob  # type: ignore[return-value]
        if len(changed_mods) == 1:
            # Return the single modified mod verbatim ONLY if already Switch LE AND it retains all
            # vanilla labels (mods authored against pre-DLC 1.0.0–1.3.0 dumps omit newer 1.5.0/DLC
            # labels such as Master Mode UI strings and must be merged additively onto vanilla).
            idx = mods.index(changed_mods[0])
            mod_labels = {e.label for e in changed_mods[0].entries}
            if van_labels.issubset(mod_labels):
                if mod_blobs[idx][8:10] == b"\xff\xfe":
                    return mod_blobs[idx]
                return serialize_msbt(changed_mods[0])
    else:
        changed_mods = mods

    merged_order: list[str] = [e.label for e in base_ref.entries]
    merged_map: dict[str, tuple[bytes, bytes | None]] = {
        e.label: (e.text_raw, e.attr_val) for e in base_ref.entries
    }

    has_atr1 = base_ref.has_atr1
    atr_size = base_ref.atr_size
    atr_is_str_pool = base_ref.atr_is_str_pool
    for m in changed_mods:
        if not has_atr1 and m.has_atr1:
            has_atr1 = True
            atr_size = m.atr_size
            atr_is_str_pool = m.atr_is_str_pool

    for m in changed_mods if van is not None else changed_mods[1:]:
        # Additive-only merge relative to vanilla: never delete vanilla labels when a mod ships
        # an older-version (e.g. pre-DLC 1.0.0) MSBT that simply lacks newer 1.5.0/DLC entries.
        for e in m.entries:
            val = (e.text_raw, e.attr_val)
            if van is None or e.label not in van_map or val != van_map[e.label]:
                if e.label not in merged_map:
                    merged_order.append(e.label)
                merged_map[e.label] = val

    out_entries = [
        MsbtEntry(label=lbl, text_raw=merged_map[lbl][0], attr_val=merged_map[lbl][1])
        for lbl in merged_order
        if lbl in merged_map
    ]
    out_msbt = MsbtFile(
        encoding=base_ref.encoding,
        version=base_ref.version,
        num_buckets=base_ref.num_buckets,
        has_atr1=has_atr1,
        atr_size=atr_size,
        atr_is_str_pool=atr_is_str_pool,
        entries=out_entries,
        extra_sections=base_ref.extra_sections,
    )
    try:
        out_bytes = serialize_msbt(out_msbt)
        parse_msbt(out_bytes)
        return out_bytes
    except Exception:
        return mod_blobs[-1]
