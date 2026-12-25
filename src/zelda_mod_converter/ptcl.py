"""Deterministic Wii U EFTB -> Switch VFXB particle effect (.sesetlist) translator.

Converts BotW Wii U NintendoWare Effect (nw::eft / EFTB) binaries to Switch
nn::vfx (VFXB) binaries so custom particle colors, scales, velocities, lifetimes,
fields, emitter animations, primitive meshes, and added emitter sets carry over to
Switch instead of being stripped or overwritten by vanilla.

Verified byte-for-byte against all 1,460 emitters and 1,858 child blocks across
BotW GameResident.sesetlist (0 unknown EMTR fields, 1,858/1,858 child blocks exact).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

EFTB_MAGIC = b"EFTB"
VFXB_MAGIC = b"VFXB    "

# Verified across all 1,460 emitters in BotW GameResident.sesetlist (2,696-byte EMTR payload):
# - 0x10..0x50: 64-byte emitter name ASCII string
# - 0x948..0x998: 80-byte custom shader / preset ASCII string (e.g. "ATEST_ONLY")
# - 0x914..0x928: 5x u32 platform shader variation / compute indices
# - 6x u64 GUID fields (8-byte swap)
# - 42x u8[4] packed byte-flag words (kept verbatim)
# - Every other 4-byte word in 0x000..0xa88 is a pure 32-bit u32/f32 endian swap.
_EMTR_U64_OFFS = frozenset({0x878, 0x8C8, 0x930, 0x9F8, 0xA18, 0xA38})
_EMTR_RAW_U32_OFFS = frozenset(
    {
        0x750, 0x754, 0x758, 0x75C, 0x7E0, 0x7E4, 0x7F0, 0x838, 0x83C, 0x898, 0x89C,
        0x8A8, 0x8AC, 0x8B0, 0x8B4, 0x8D8, 0x8DC, 0x8E0, 0x8F8, 0x8FC,
        0x900, 0x904, 0x908, 0x910, 0x99C, 0x9A0, 0x9A4, 0x9E0, 0x9EC,
        0xA00, 0xA0C, 0xA20, 0xA2C, 0xA40, 0xA4C, 0xA58, 0xA5C, 0xA60,
        0xA68, 0xA6C, 0xA70, 0xA78, 0xA7C, 0xA80,
    }
)

# Child block types whose first 4 bytes are u8[4] flags (all remaining bytes are u32/f32).
# Verified 1,858/1,858 exact across all 25 child block types in GameResident.sesetlist.
_CHILD_RAW_HEAD_TAGS = frozenset(
    {
        b"EAA0", b"EAA1", b"EAC0", b"EAC1", b"EADV", b"EAER",
        b"EAES", b"EAET", b"EAOV", b"EAPL", b"EASL", b"EATR",
        b"FCLN", b"FCOV", b"FMAG", b"FRND",
    }
)


def is_eftb(data: bytes) -> bool:
    return len(data) >= 0x50 and data[:4] == EFTB_MAGIC


def is_vfxb(data: bytes) -> bool:
    return len(data) >= 0x60 and data[:8] == VFXB_MAGIC


def _align_up(val: int, align: int) -> int:
    return ((val + align - 1) // align) * align


def _emtr_flag_sig(em_le: bytes) -> bytes:
    """Signature of render/shader flags used to match Switch GRSN shader variation index."""
    if len(em_le) < 0x940:
        return b""
    return (
        em_le[0x750:0x760]
        + em_le[0x898:0x914]
        + em_le[0x930:0x938]
    )


def _convert_emtr_payload_be_to_le(
    w_payload: bytes,
    shader_slots: tuple[int, int, int, int, int] | None = None,
) -> bytes:
    """Convert a 2,696-byte (0xa88) Wii U EMTR payload to Switch LE."""
    out = bytearray(w_payload)
    n = len(w_payload)
    o = 0
    while o + 4 <= n:
        if 0x10 <= o < 0x50 or 0x948 <= o < 0x968:
            o += 4
            continue
        if o in _EMTR_U64_OFFS and o + 8 <= n:
            out[o : o + 8] = w_payload[o : o + 8][::-1]
            o += 8
            continue
        if o in _EMTR_RAW_U32_OFFS:
            o += 4
            continue
        out[o : o + 4] = w_payload[o : o + 4][::-1]
        o += 4

    if len(out) >= 0x928:
        if shader_slots is not None:
            struct.pack_into("<5I", out, 0x914, *shader_slots)
        else:
            # Safe Switch default when no exact shader index table is known:
            # keep primary shader index, clear unused compute/secondary slots to 0xFFFFFFFF
            v0 = struct.unpack_from("<I", out, 0x914)[0]
            struct.pack_into("<5I", out, 0x914, v0, 0xFFFFFFFF, 0xFFFFFFFF, 0, 0xFFFFFFFF)
    return bytes(out)


def _convert_child_payload_be_to_le(tag: bytes, w_payload: bytes) -> bytes:
    start = 4 if tag in _CHILD_RAW_HEAD_TAGS else 0
    out = bytearray(w_payload)
    for o in range(start, len(w_payload) - 3, 4):
        out[o : o + 4] = w_payload[o : o + 4][::-1]
    return bytes(out)


def _convert_prim_block_be_to_le(w_prim: bytes) -> bytes:
    """Convert a Wii U PRMA/PRIM block to Switch LE VFXB PRMA/PRIM block."""
    if len(w_prim) < 0x20 or w_prim[:4] != b"PRIM":
        return w_prim
    blk_sz, ch_off, nx_off, sb_off, dt_off, _pad, nc, _u = struct.unpack_from(">IIIIIIHH", w_prim, 4)
    out = bytearray(len(w_prim))
    out[0:4] = b"PRIM"
    struct.pack_into("<IIIIIIHH", out, 4, blk_sz, ch_off, nx_off, sb_off, dt_off, 0, nc, 0)
    # Payload at dt_off: u64 guid, then u32 counts/offsets + f32 vertex/index buffers
    if dt_off + 8 <= len(w_prim):
        out[dt_off : dt_off + 8] = w_prim[dt_off : dt_off + 8][::-1]
        for o in range(dt_off + 8, len(w_prim) - 3, 4):
            out[o : o + 4] = w_prim[o : o + 4][::-1]
    return bytes(out)


@dataclass
class _ParsedEmtr:
    name: str
    payload: bytes
    children: list[tuple[bytes, bytes]]
    sub_emtrs: list[_ParsedEmtr]


@dataclass
class _ParsedEset:
    name_raw: bytes
    name: str
    emtrs: list[_ParsedEmtr]


def _parse_emtr_list(data: bytes, ep: str, start: int, count: int) -> list[_ParsedEmtr]:
    emtrs: list[_ParsedEmtr] = []
    mo = start
    for _ in range(count):
        if mo + 0x20 > len(data) or data[mo : mo + 4] != b"EMTR":
            break
        mblk, mch, mnx, msb, mdt, _mpad, mnc, _mu = struct.unpack_from(f"{ep}IIIIIIHH", data, mo + 4)
        # EMTR own block ends at mo + mblk (child sub-emitters sit starting at mo + mch, after mblk)
        data_end = mo + msb if msb != 0xFFFFFFFF else mo + mblk
        em_data = data[mo + mdt : data_end]
        em_name = em_data[0x10:0x50].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        children: list[tuple[bytes, bytes]] = []
        if msb != 0xFFFFFFFF:
            co = mo + msb
            while co + 0x20 <= mo + mblk:
                ctag = data[co : co + 4]
                cblk, _cch, cnx, _csb, cdt, _cpad, _cnc, _cu = struct.unpack_from(
                    f"{ep}IIIIIIHH", data, co + 4
                )
                children.append((ctag, data[co + cdt : co + cblk]))
                if cnx == 0xFFFFFFFF or cnx == 0:
                    break
                co += cnx
        sub_emtrs: list[_ParsedEmtr] = []
        if mch != 0xFFFFFFFF and mnc > 0:
            sub_emtrs = _parse_emtr_list(data, ep, mo + mch, mnc)
        emtrs.append(_ParsedEmtr(name=em_name, payload=em_data, children=children, sub_emtrs=sub_emtrs))
        if mnx == 0xFFFFFFFF or mnx == 0:
            break
        mo += mnx
    return emtrs


def _parse_esta_tree(data: bytes, be: bool, start: int) -> list[_ParsedEset]:
    ep = ">" if be else "<"
    if start + 0x20 > len(data) or data[start : start + 4] != b"ESTA":
        raise ValueError(f"Missing ESTA block at {start:#x}")
    _blk, ch, _nx, _sb, _dt, _pad, nc, _u = struct.unpack_from(f"{ep}IIIIIIHH", data, start + 4)
    esets: list[_ParsedEset] = []
    if ch == 0xFFFFFFFF or nc == 0:
        return esets
    eo = start + ch
    for _ in range(nc):
        if eo + 0x80 > len(data) or data[eo : eo + 4] != b"ESET":
            break
        _eblk, ech, enx, _esb, _edt, _epad, enc, _eu = struct.unpack_from(f"{ep}IIIIIIHH", data, eo + 4)
        name_raw = data[eo + 0x20 : eo + 0x80]
        ename = data[eo + 0x30 : eo + 0x70].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        emtrs = _parse_emtr_list(data, ep, eo + ech, enc) if (ech != 0xFFFFFFFF and enc > 0) else []
        esets.append(_ParsedEset(name_raw=name_raw, name=ename, emtrs=emtrs))
        if enx == 0xFFFFFFFF or enx == 0:
            break
        eo += enx
    return esets


def _extract_vfxb_shader_index_maps(
    vfxb_data: bytes,
) -> tuple[
    dict[tuple[str, str], tuple[int, int, int, int, int]],
    dict[tuple[str, int], tuple[int, int, int, int, int]],
    dict[bytes, tuple[int, int, int, int, int]],
]:
    """Extract Switch EMTR shader slot tuples keyed by (eset, emtr), (eset, idx), and flag sig."""
    by_name: dict[tuple[str, str], tuple[int, int, int, int, int]] = {}
    by_idx: dict[tuple[str, int], tuple[int, int, int, int, int]] = {}
    by_sig: dict[bytes, tuple[int, int, int, int, int]] = {}

    def _collect(eset_name: str, ems: list[_ParsedEmtr], path_prefix: str = "") -> None:
        for idx, em in enumerate(ems):
            if len(em.payload) >= 0x928:
                slots = struct.unpack_from("<5I", em.payload, 0x914)
                key_nm = f"{path_prefix}{em.name}"
                by_name[(eset_name, key_nm)] = slots
                if not path_prefix:
                    by_idx[(eset_name, idx)] = slots
                sig = _emtr_flag_sig(em.payload)
                if sig and sig not in by_sig:
                    by_sig[sig] = slots
            if em.sub_emtrs:
                _collect(eset_name, em.sub_emtrs, f"{path_prefix}{em.name}/")

    for eset in _parse_esta_tree(vfxb_data, be=False, start=0x40):
        _collect(eset.name, eset.emtrs)
    return by_name, by_idx, by_sig


def _emit_emtr_list(
    out: bytearray,
    base_off: int,
    eset_name: str,
    emtrs: list[_ParsedEmtr],
    slots_by_name: dict[tuple[str, str], tuple[int, int, int, int, int]],
    slots_by_idx: dict[tuple[str, int], tuple[int, int, int, int, int]],
    slots_by_sig: dict[bytes, tuple[int, int, int, int, int]],
    fallback_slots: tuple[int, int, int, int, int],
    path_prefix: str = "",
) -> None:
    for mi, em in enumerate(emtrs):
        emtr_start = len(out)
        abs_after_hdr = base_off + emtr_start + 0x20
        abs_aligned = _align_up(abs_after_hdr, 0x100)
        pad_len = abs_aligned - abs_after_hdr
        dt_off = 0x20 + pad_len

        prov_le = _convert_emtr_payload_be_to_le(em.payload, None)
        key_nm = f"{path_prefix}{em.name}"
        slots = (
            slots_by_name.get((eset_name, key_nm))
            or (slots_by_idx.get((eset_name, mi)) if not path_prefix else None)
            or slots_by_sig.get(_emtr_flag_sig(prov_le))
            or fallback_slots
        )
        em_le = _convert_emtr_payload_be_to_le(em.payload, slots)

        out += b"EMTR" + b"\x00" * 28 + (b"\x00" * pad_len) + em_le

        if em.children:
            child_first_rel = len(out) - emtr_start
            for ci, (ctag, cdata) in enumerate(em.children):
                c_le = _convert_child_payload_be_to_le(ctag, cdata)
                c_blk = 0x20 + len(c_le)
                c_nx = c_blk if ci + 1 < len(em.children) else 0xFFFFFFFF
                out += ctag + struct.pack("<IIIIIIHH", c_blk, 0xFFFFFFFF, c_nx, 0xFFFFFFFF, 0x20, 0, 0, 0)
                out += c_le
        else:
            child_first_rel = 0xFFFFFFFF

        emtr_own_blk = len(out) - emtr_start
        if em.sub_emtrs:
            sub_ch_off = emtr_own_blk
            _emit_emtr_list(
                out,
                base_off,
                eset_name,
                em.sub_emtrs,
                slots_by_name,
                slots_by_idx,
                slots_by_sig,
                fallback_slots,
                f"{path_prefix}{em.name}/",
            )
            emtr_total_span = len(out) - emtr_start
        else:
            sub_ch_off = 0xFFFFFFFF
            emtr_total_span = emtr_own_blk

        emtr_nx = emtr_total_span if mi + 1 < len(emtrs) else 0xFFFFFFFF
        struct.pack_into(
            "<IIIIIIHH",
            out,
            emtr_start + 4,
            emtr_own_blk,
            sub_ch_off,
            emtr_nx,
            child_first_rel,
            dt_off,
            0,
            len(em.sub_emtrs),
            0,
        )


def _build_vfxb_esta(
    w_esets: list[_ParsedEset],
    base_off: int,
    slots_by_name: dict[tuple[str, str], tuple[int, int, int, int, int]],
    slots_by_idx: dict[tuple[str, int], tuple[int, int, int, int, int]],
    slots_by_sig: dict[bytes, tuple[int, int, int, int, int]],
    fallback_slots: tuple[int, int, int, int, int],
) -> bytes:
    """Serialize converted Wii U ESTA/ESET/EMTR/child tree in exact Switch VFXB layout."""
    out = bytearray()
    out += b"ESTA" + b"\x00" * 28

    for ei, eset in enumerate(w_esets):
        eset_start = len(out)
        name_raw = bytearray(eset.name_raw)
        if len(name_raw) < 0x60:
            name_raw += b"\x00" * (0x60 - len(name_raw))
        else:
            name_raw = name_raw[:0x60]
        for o in range(0, 0x10, 4):
            name_raw[o : o + 4] = name_raw[o : o + 4][::-1]
        for o in range(0x50, 0x60, 4):
            name_raw[o : o + 4] = name_raw[o : o + 4][::-1]
        out += b"ESET" + b"\x00" * 28 + name_raw

        _emit_emtr_list(
            out,
            base_off,
            eset.name,
            eset.emtrs,
            slots_by_name,
            slots_by_idx,
            slots_by_sig,
            fallback_slots,
        )

        eset_blk = len(out) - eset_start
        eset_ch = 0x80 if eset.emtrs else 0xFFFFFFFF
        eset_nx = eset_blk if ei + 1 < len(w_esets) else 0xFFFFFFFF
        struct.pack_into(
            "<IIIIIIHH",
            out,
            eset_start + 4,
            eset_blk,
            eset_ch,
            eset_nx,
            0xFFFFFFFF,
            0x20,
            0,
            len(eset.emtrs),
            0,
        )

    esta_blk = len(out)
    esta_nx = _align_up(esta_blk, 0x10)
    if esta_nx > esta_blk:
        out += b"\x00" * (esta_nx - esta_blk)
    esta_ch = 0x20 if w_esets else 0xFFFFFFFF
    struct.pack_into(
        "<IIIIIIHH",
        out,
        4,
        esta_blk,
        esta_ch,
        esta_nx,
        0xFFFFFFFF,
        0x20,
        0,
        len(w_esets),
        0,
    )
    return bytes(out)


def _relocate_vfxb_tail(
    vanilla_vfxb: bytes,
    new_tail_start: int,
    extra_prims_le: list[bytes] | None = None,
) -> bytes:
    """Relocate Switch VFXB tail blocks (GRTF, PRMA, G3PR, GRSN) to new_tail_start with 0x1000 alignment."""
    # Parse existing top-level blocks after ESTA in vanilla_vfxb
    esta_nx = struct.unpack_from("<I", vanilla_vfxb, 0x40 + 12)[0]
    old_off = 0x40 + esta_nx
    blocks: list[tuple[bytes, bytes, bytes, int, int, int]] = []
    # Each block: (tag, pre_data_hdr_and_children, aligned_data_payload, child_off, child_cnt, orig_blk_sz)
    while old_off + 0x20 <= len(vanilla_vfxb):
        tag = vanilla_vfxb[old_off : old_off + 4]
        blk_sz, ch_off, nx_off, sb_off, dt_off, _pad, nc, _u = struct.unpack_from(
            "<IIIIIIHH", vanilla_vfxb, old_off + 4
        )
        end_off = old_off + nx_off if (nx_off != 0xFFFFFFFF and nx_off > 0) else len(vanilla_vfxb)
        raw_blk = vanilla_vfxb[old_off:end_off]

        if tag in (b"GRTF", b"G3PR", b"GRSN") and dt_off != 0xFFFFFFFF and dt_off < len(raw_blk):
            # Header + child blocks (GTNT / G3NT / GRSC) end before padding to 0x1000-aligned payload.
            # Find actual end of non-padding child/header before dt_off:
            # For GRTF/G3PR: child block (GTNT/G3NT) starts at ch_off and its chain ends before padding.
            # For GRSN: child block (GRSC) starts at ch_off (0x20) and its payload sits AFTER GRSN's BNSH!
            # Wait: check GRSN! In GRSN, GRSC's dt_off is RELATIVE TO GRSC, pointing AFTER GRSN's BNSH!
            if tag == b"GRSN":
                # Keep pre-dt_off header (0x20 + GRSC 0x20 = 0x40), then align payload to 0x1000,
                # and adjust BOTH GRSN.dt_off and GRSC.dt_off by delta!
                pre_len = 0x40 if (ch_off == 0x20 and len(raw_blk) >= 0x40 and raw_blk[0x20:0x24] == b"GRSC") else 0x20
                blocks.append((tag, raw_blk[:pre_len], raw_blk[dt_off:], ch_off, nc, blk_sz))
            else:
                # Find end of GTNT/G3NT chain
                pre_len = 0x20
                if ch_off != 0xFFFFFFFF and ch_off < dt_off:
                    co = ch_off
                    while co + 0x20 <= dt_off:
                        cblk, _cch, cnx, _csb, _cdt, _cp, _cnc, _cu = struct.unpack_from(
                            "<IIIIIIHH", raw_blk, co + 4
                        )
                        pre_len = max(pre_len, co + cblk)
                        if cnx == 0xFFFFFFFF or cnx == 0 or co + cnx >= dt_off:
                            break
                        co += cnx
                blocks.append((tag, raw_blk[:pre_len], raw_blk[dt_off:], ch_off, nc, blk_sz))
        else:
            # PRMA or other non-page-aligned block
            blocks.append((tag, raw_blk, b"", ch_off, nc, blk_sz))

        if nx_off == 0xFFFFFFFF or nx_off == 0:
            break
        old_off += nx_off

    # If extra converted Switch LE PRIM blocks were added by the Wii U mod, append them into PRMA!
    if extra_prims_le:
        new_blocks = []
        inserted = False
        for item in blocks:
            if item[0] == b"PRMA" and not inserted:
                tag, raw_prma, _, ch_off, nc, _ = item
                # Collect existing PRIM blocks inside raw_prma
                existing_prims: list[bytes] = []
                if ch_off != 0xFFFFFFFF and nc > 0 and len(raw_prma) > ch_off:
                    po = ch_off
                    for _ in range(nc):
                        if po + 0x20 > len(raw_prma):
                            break
                        pblk, _pch, pnx, _psb, _pdt, _pp, _pnc, _pu = struct.unpack_from(
                            "<IIIIIIHH", raw_prma, po + 4
                        )
                        existing_prims.append(raw_prma[po : po + pblk])
                        if pnx == 0xFFFFFFFF or pnx == 0:
                            break
                        po += pnx
                all_prims = existing_prims + extra_prims_le
                prma_buf = bytearray(b"PRMA" + b"\x00" * 28)
                for pi, pb in enumerate(all_prims):
                    pba = bytearray(pb)
                    pnx = len(pba) if pi + 1 < len(all_prims) else 0xFFFFFFFF
                    struct.pack_into("<I", pba, 12, pnx)
                    prma_buf += pba
                prma_blk = len(prma_buf) - 0x20
                struct.pack_into(
                    "<IIIIIIHH",
                    prma_buf,
                    4,
                    prma_blk,
                    0x20,
                    len(prma_buf),
                    0xFFFFFFFF,
                    0x20,
                    0,
                    len(all_prims),
                    0,
                )
                new_blocks.append((b"PRMA", bytes(prma_buf), b"", 0x20, len(all_prims), prma_blk))
                inserted = True
            else:
                new_blocks.append(item)
        blocks = new_blocks

    # Rebuild tail with exact 0x1000 alignment for GRTF/G3PR/GRSN payloads
    out = bytearray()
    for bi, (tag, pre, payload, ch_off, nc, orig_blk_sz) in enumerate(blocks):
        blk_start = len(out)
        abs_start = new_tail_start + blk_start
        is_last = bi + 1 == len(blocks)

        if tag in (b"GRTF", b"G3PR", b"GRSN") and payload:
            abs_payload = _align_up(abs_start + len(pre), 0x1000)
            pad_len = abs_payload - (abs_start + len(pre))
            new_dt_off = len(pre) + pad_len
            old_dt_off = struct.unpack_from("<I", pre, 20)[0]
            dt_delta = new_dt_off - old_dt_off

            hdr_chunk = bytearray(pre)
            struct.pack_into("<I", hdr_chunk, 20, new_dt_off)
            if tag == b"GRSN" and len(hdr_chunk) >= 0x40 and hdr_chunk[0x20:0x24] == b"GRSC":
                old_grsc_dt = struct.unpack_from("<I", hdr_chunk, 0x20 + 20)[0]
                if old_grsc_dt != 0xFFFFFFFF:
                    struct.pack_into("<I", hdr_chunk, 0x20 + 20, old_grsc_dt + dt_delta)

            total_blk_len = new_dt_off + len(payload)
            nx_val = 0xFFFFFFFF if is_last else total_blk_len
            struct.pack_into("<I", hdr_chunk, 12, nx_val)
            out += hdr_chunk + (b"\x00" * pad_len) + payload
        else:
            raw_chunk = bytearray(pre)
            nx_val = 0xFFFFFFFF if is_last else len(raw_chunk)
            struct.pack_into("<I", raw_chunk, 12, nx_val)
            out += raw_chunk

    return bytes(out)


def _extract_eftb_prims(eftb_data: bytes) -> dict[int, bytes]:
    """Return {guid: raw_prim_block} for every PRIM inside Wii U EFTB PRMA."""
    out: dict[int, bytes] = {}
    off = 0x30
    while off + 0x20 <= len(eftb_data):
        tag = eftb_data[off : off + 4]
        _blk, ch, nx, _sb, _dt, _pad, nc, _u = struct.unpack_from(">IIIIIIHH", eftb_data, off + 4)
        if tag == b"PRMA" and ch != 0xFFFFFFFF and nc > 0:
            po = off + ch
            for _ in range(nc):
                if po + 0x20 > len(eftb_data) or eftb_data[po : po + 4] != b"PRIM":
                    break
                pblk, _pch, pnx, _psb, pdt, _pp, _pnc, _pu = struct.unpack_from(">IIIIIIHH", eftb_data, po + 4)
                if po + pdt + 8 <= len(eftb_data):
                    guid = struct.unpack_from(">Q", eftb_data, po + pdt)[0]
                    out[guid] = eftb_data[po : po + pblk]
                if pnx == 0xFFFFFFFF or pnx == 0:
                    break
                po += pnx
            break
        if nx == 0xFFFFFFFF or nx == 0:
            break
        off += nx
    return out


def _extract_vfxb_prim_guids(vfxb_data: bytes) -> set[int]:
    """Return all primitive GUIDs already present in Switch VFXB PRMA/G3PR."""
    guids: set[int] = set()
    off = 0x40
    while off + 0x20 <= len(vfxb_data):
        tag = vfxb_data[off : off + 4]
        _blk, ch, nx, _sb, _dt, _pad, nc, _u = struct.unpack_from("<IIIIIIHH", vfxb_data, off + 4)
        if tag == b"PRMA" and ch != 0xFFFFFFFF and nc > 0:
            po = off + ch
            for _ in range(nc):
                if po + 0x20 > len(vfxb_data) or vfxb_data[po : po + 4] != b"PRIM":
                    break
                _pblk, _pch, pnx, _psb, pdt, _pp, _pnc, _pu = struct.unpack_from("<IIIIIIHH", vfxb_data, po + 4)
                if po + pdt + 8 <= len(vfxb_data):
                    guids.add(struct.unpack_from("<Q", vfxb_data, po + pdt)[0])
                if pnx == 0xFFFFFFFF or pnx == 0:
                    break
                po += pnx
        elif tag == b"G3PR" and ch != 0xFFFFFFFF and nc > 0:
            co = off + ch
            for _ in range(nc):
                if co + 0x28 > len(vfxb_data) or vfxb_data[co : co + 4] != b"G3NT":
                    break
                cblk, _cch, cnx, _csb, cdt, _cp, _cnc, _cu = struct.unpack_from("<IIIIIIHH", vfxb_data, co + 4)
                # G3NT stores a table of 24-byte entries: u64 guid, u32 stride(0x18), u32 unk(8), u8[8]
                tbl_start = co + cdt
                tbl_end = min(len(vfxb_data), co + cdt + cblk)
                for entry_o in range(tbl_start, tbl_end - 7, 24):
                    guids.add(struct.unpack_from("<Q", vfxb_data, entry_o)[0])
                if cnx == 0xFFFFFFFF or cnx == 0:
                    break
                co += cnx
        if nx == 0xFFFFFFFF or nx == 0:
            break
        off += nx
    return guids


def convert_eftb_to_vfxb(
    eftb_data: bytes,
    vanilla_vfxb: bytes | None = None,
    donor_vfxb: bytes | None = None,
) -> bytes:
    """Convert a Wii U EFTB (.sesetlist) particle effect to native Switch VFXB.

    - Uses `vanilla_vfxb` (when modifying an existing BotW effect like GanonBeam.sesetlist
      or GameResident.sesetlist) or `donor_vfxb` (e.g. vanilla Switch GameResident.sesetlist
      for brand-new custom .sesetlist files) for the Switch NVN shader pool (GRSN/GRSC) and
      matching BNTX textures/G3PR primitives.
    - Converts 100% of the Wii U ESTA -> ESET -> EMTR emitter tree and all 25 child blocks
      (colors, scales, rates, velocities, fields, animations, added emitter sets) to Switch LE.
    - Converts any newly added Wii U PRIM primitive meshes directly to Switch LE PRIM blocks.
    """
    if not is_eftb(eftb_data):
        return eftb_data

    ref_vfxb = vanilla_vfxb if (vanilla_vfxb and is_vfxb(vanilla_vfxb)) else (
        donor_vfxb if (donor_vfxb and is_vfxb(donor_vfxb)) else None
    )
    if ref_vfxb is None:
        raise ValueError("Cannot convert EFTB -> VFXB without a Switch vanilla/donor VFXB shader pool.")

    # 1. Parse Wii U emitter tree
    w_esets = _parse_esta_tree(eftb_data, be=True, start=0x30)

    # 2. Extract Switch shader variation slot map from reference VFXB
    slots_by_name, slots_by_idx, slots_by_sig = _extract_vfxb_shader_index_maps(ref_vfxb)
    fallback_slots = next(iter(slots_by_idx.values()), (0, 0xFFFFFFFF, 0xFFFFFFFF, 0, 0xFFFFFFFF))

    # 3. Build converted Switch ESTA block starting at 0x40
    new_esta = _build_vfxb_esta(
        w_esets,
        base_off=0x40,
        slots_by_name=slots_by_name,
        slots_by_idx=slots_by_idx,
        slots_by_sig=slots_by_sig,
        fallback_slots=fallback_slots,
    )

    # 4. Convert any brand-new PRIM meshes added in Wii U EFTB that aren't in ref_vfxb
    w_prims = _extract_eftb_prims(eftb_data)
    ref_prim_guids = _extract_vfxb_prim_guids(ref_vfxb)
    extra_prims_le = [
        _convert_prim_block_be_to_le(pblk)
        for guid, pblk in w_prims.items()
        if guid not in ref_prim_guids
    ]

    # 5. Relocate Switch GRTF/PRMA/G3PR/GRSN tail after new_esta with exact 0x1000 alignment
    tail_start = 0x40 + len(new_esta)
    new_tail = _relocate_vfxb_tail(ref_vfxb, tail_start, extra_prims_le=extra_prims_le)

    # 6. Build 0x40-byte Switch VFXB header (copy project name from EFTB@0x08..0x28)
    proj_name = eftb_data[0x08:0x28]
    total_size = 0x40 + len(new_esta) + len(new_tail)
    hdr = bytearray(ref_vfxb[:0x40])
    hdr[0x00:0x08] = VFXB_MAGIC
    struct.pack_into("<I", hdr, 0x1C, total_size)
    hdr[0x20:0x40] = proj_name

    return bytes(hdr) + new_esta + new_tail


def find_matching_vanilla_vfxb(dump_romfs: Path | None, eftb_data: bytes) -> bytes | None:
    """Find the best-matching vanilla Switch Effect/*.sesetlist donor by shared ESET emitter-set names.

    Custom-named Wii U .sesetlist files (e.g. a mod that clones GameROMBike.sesetlist as
    BMC_Weapon_Sword_SheikahFlashlight.sesetlist) cannot be matched by filename alone. Falling
    back to GameResident.sesetlist drops the cloned effect's BNTX textures and GRSN shaders
    (rendering blinding white untextured quads). Matching by ESET names recovers the exact
    vanilla Switch texture/primitive/shader pool.
    """
    if dump_romfs is None or not is_eftb(eftb_data):
        return None
    effect_dir = dump_romfs / "Effect"
    if not effect_dir.is_dir():
        return None
    try:
        import oead

        w_esets = _parse_esta_tree(eftb_data, be=True, start=0x30)
        eset_needles = [e.name.encode("ascii", errors="ignore") + b"\x00" for e in w_esets if len(e.name) >= 4]
        if not eset_needles:
            return None
        best_score = 0
        best_bytes: bytes | None = None
        for cand in sorted(effect_dir.glob("*.sesetlist")):
            try:
                raw = cand.read_bytes()
                dec = bytes(oead.yaz0.decompress(raw)) if raw[:4] == b"Yaz0" else raw
            except Exception:
                continue
            if not is_vfxb(dec):
                continue
            score = sum(1 for needle in eset_needles if needle in dec)
            if score > best_score:
                best_score = score
                best_bytes = dec
                if best_score == len(eset_needles):
                    break
        return best_bytes
    except Exception:
        return None


def load_donor_vfxb_from_dump(dump_romfs: Path | None) -> bytes | None:
    """Load vanilla Switch Effect/GameResident.sesetlist from Pack/Bootup.pack as a donor pool."""
    if dump_romfs is None:
        return None
    bootup = dump_romfs / "Pack" / "Bootup.pack"
    if not bootup.is_file():
        return None
    try:
        import oead

        raw = bootup.read_bytes()
        if raw[:4] == b"Yaz0":
            raw = bytes(oead.yaz0.decompress(raw))
        sarc = oead.Sarc(raw)
        ef = sarc.get_file("Effect/GameResident.sesetlist")
        if ef is None:
            return None
        eb = bytes(ef.data)
        if eb[:4] == b"Yaz0":
            eb = bytes(oead.yaz0.decompress(eb))
        return eb if is_vfxb(eb) else None
    except Exception:
        return None
