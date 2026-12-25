"""Deterministic Wii U (BE) <-> Switch (LE) converter for Nintendo XLink2 (.sbelnk / .sbslnk).

Verified byte-for-byte (0 diffs across all 7,308,096 bytes of ELink2DB.sbelnk + SLink2DB.sbslnk)
against BotW Wii U / Switch 1.5.0.
"""

from __future__ import annotations

import struct

XLNK_MAGIC = b"XLNK"


def is_xlnk(data: bytes) -> bool:
    return len(data) >= 0x48 and data[:4] == XLNK_MAGIC


def is_xlnk_big_endian(data: bytes) -> bool | None:
    """Detect XLNK endianness from dataSize == len(data) and version sanity."""
    if not is_xlnk(data):
        return None
    be_sz, be_ver = struct.unpack_from(">II", data, 4)
    le_sz, le_ver = struct.unpack_from("<II", data, 4)
    be_ok = be_sz == len(data) and 1 <= be_ver <= 100
    le_ok = le_sz == len(data) and 1 <= le_ver <= 100
    if be_ok and not le_ok:
        return True
    if le_ok and not be_ok:
        return False
    # Fallback on version field magnitude (BotW uses v28 SLink2 / v30 ELink2)
    if 1 <= be_ver <= 100 and not (1 <= le_ver <= 100):
        return True
    if 1 <= le_ver <= 100 and not (1 <= be_ver <= 100):
        return False
    return None


def convert_xlnk_bytes(data: bytes, dst_big_endian: bool) -> bytes:
    """Convert a Nintendo XLink2 (ELink2DB / SLink2DB) binary between BE and LE."""
    src_be = is_xlnk_big_endian(data)
    if src_be is None or src_be == dst_big_endian:
        return data

    ep = ">" if src_be else "<"
    out = bytearray(data)

    def s4(a: int, b: int) -> None:
        for o in range(a, b, 4):
            out[o : o + 4] = data[o : o + 4][::-1]

    def s2(a: int, b: int) -> None:
        for o in range(a, b, 2):
            out[o : o + 2] = data[o : o + 2][::-1]

    def s8(o: int) -> None:
        out[o : o + 8] = data[o : o + 8][::-1]

    (
        data_size,
        _ver,
        _num_res_param,
        num_res_asset_param,
        _num_res_trig_ovr,
        trig_ovr_pos,
        loc_prop_name_pos,
        num_loc_prop_name,
        num_loc_prop_enum,
        num_direct_val,
        num_rand,
        num_curve,
        num_curve_pt,
        ex_region_pos,
        num_user,
        cond_pos,
        name_pos,
    ) = struct.unpack_from(f"{ep}17I", data, 4)

    if data_size > len(data) or name_pos > len(data) or cond_pos > name_pos:
        raise ValueError(f"Invalid XLNK header offsets (size={data_size}, cond={cond_pos:#x}, name={name_pos:#x})")

    # 1. File header + userDataHashArray + userDataOffsetArray + ParamDefineTable header & defs
    pdt_off = 0x48 + num_user * 8
    pdt_size, n_up, n_ap, _n_uap, n_tp = struct.unpack_from(f"{ep}5I", data, pdt_off)
    pdt_str = pdt_off + 20 + (n_up + n_ap + n_tp) * 12
    pdt_end = pdt_off + pdt_size
    s4(4, pdt_str)
    # (pdt_str..pdt_end is ASCII string pool — stays verbatim)

    # 2. AssetParamTable: num_res_asset_param entries of (u64 bitmask + popcount(bitmask) * u32)
    o = pdt_end
    for _ in range(num_res_asset_param):
        mask = struct.unpack_from(f"{ep}Q", data, o)[0]
        s8(o)
        cnt = mask.bit_count()
        s4(o + 8, o + 8 + cnt * 4)
        o += 8 + cnt * 4

    # 3. TriggerOverwriteParamTable + LocalPropertyNameRef + LocalPropertyEnumNameRef + DirectValue + Random
    curve_off = loc_prop_name_pos + (num_loc_prop_name + num_loc_prop_enum + num_direct_val) * 4 + num_rand * 8
    s4(trig_ovr_pos, curve_off)

    # 4. CurveTable: num_curve * 20 bytes (4x u16, 2x u32, 2x u16)
    dst_ep = ">" if dst_big_endian else "<"
    for i in range(num_curve):
        co = curve_off + i * 20
        out[co : co + 20] = struct.pack(
            f"{dst_ep}HHHHIIHH", *struct.unpack_from(f"{ep}HHHHIIHH", data, co)
        )

    # 5. CurvePointTable: num_curve_pt * 8 bytes (2x f32)
    s4(curve_off + num_curve * 20, ex_region_pos)

    # 6. User offset array + SLink2 ExRegion (if present before first user)
    u_offs = list(struct.unpack_from(f"{ep}{num_user}I", data, 0x48 + num_user * 4)) if num_user else []
    u_sorted = sorted(set(u_offs)) + [cond_pos]

    if u_sorted and u_sorted[0] > ex_region_pos:
        p = ex_region_pos
        while p + 4 <= u_sorted[0]:
            cnt = struct.unpack_from(f"{ep}I", data, p)[0]
            s4(p, p + 4)
            p += 4
            for _ in range(cnt):
                if p + 8 > u_sorted[0]:
                    break
                s4(p, p + 4)
                # Trailing 4 bytes are byte-packed flags (u8[4]) — stay verbatim
                p += 8

    # 7. ResUser blocks
    for idx in range(len(u_sorted) - 1):
        us, ue = u_sorted[idx], u_sorted[idx + 1]
        if us + 0x30 > ue:
            continue
        uh = struct.unpack_from(f"{ep}12I", data, us)
        (
            _is_setup,
            n_lp,
            n_ct,
            _n_asset,
            _n_rc2,
            n_act_slot,
            n_act,
            n_act_trig,
            n_prop,
            n_prop_trig,
            n_alw_trig,
            trig_pos,
        ) = uh
        s4(us, us + 0x30)

        up_start = us + 0x30
        lp_start = up_start + n_up * 4
        s4(up_start, lp_start)

        id_start = lp_start + n_lp * 4
        s4(lp_start, id_start)

        # sortedAssetIdTable: n_ct * u16, 4-byte padded
        act_start = id_start + ((n_ct * 2 + 3) // 4) * 4
        s2(id_start, act_start)

        # ResAssetCallTable: n_ct * 32 bytes
        p = act_start
        for _ in range(n_ct):
            s4(p, p + 4)
            s2(p + 4, p + 8)
            s4(p + 8, p + 32)
            p += 32

        # Containers: p .. us + trig_pos
        tr_abs = us + trig_pos
        while p + 12 <= tr_abs:
            ctype = struct.unpack_from(f"{ep}I", data, p)[0]
            if ctype == 0:  # Switch container: 24 B (5x u32, s16, u8, u8)
                s4(p, p + 20)
                s2(p + 20, p + 22)
                p += 24
            elif ctype in (1, 2, 3, 4, 5, 6):
                s4(p, p + 12)
                p += 12
            else:
                s4(p, tr_abs)
                break

        # Trigger tables: tr_abs .. ue
        p = tr_abs
        # ResActionSlot: n_act_slot * 8 B (u32, s16, s16)
        for _ in range(n_act_slot):
            s4(p, p + 4)
            s2(p + 4, p + 8)
            p += 8
        # ResAction: n_act * 12 B (3x u32)
        s4(p, p + n_act * 12)
        p += n_act * 12
        # ResActionTrigger: n_act_trig * 24 B (4x u32, 2x u16, u32)
        for _ in range(n_act_trig):
            s4(p, p + 16)
            s2(p + 16, p + 20)
            s4(p + 20, p + 24)
            p += 24
        # ResProperty: n_prop * 16 B (4x u32)
        s4(p, p + n_prop * 16)
        p += n_prop * 16
        # ResPropertyTrigger: n_prop_trig * 20 B (3x u32, 2x u16, u32)
        for _ in range(n_prop_trig):
            s4(p, p + 12)
            s2(p + 12, p + 16)
            s4(p + 16, p + 20)
            p += 20
        # ResAlwaysTrigger: n_alw_trig * 16 B (2x u32, 2x u16, u32)
        for _ in range(n_alw_trig):
            s4(p, p + 8)
            s2(p + 8, p + 12)
            s4(p + 12, p + 16)
            p += 16

    # 8. ConditionTable: cond_pos .. name_pos
    p = cond_pos
    while p + 8 <= name_pos:
        ctype = struct.unpack_from(f"{ep}I", data, p)[0]
        if ctype == 0:  # Switch condition: 20 B (4x u32, s16, u8, u8)
            s4(p, p + 16)
            s2(p + 16, p + 18)
            p += 20
        elif ctype in (1, 2, 4):  # Random / Random2 / Sequence: 8 B (2x u32/f32)
            s4(p, p + 8)
            p += 8
        elif ctype == 3:  # Blend: 12 B (3x u32/f32)
            s4(p, p + 12)
            p += 12
        else:
            s4(p, name_pos)
            break

    # 9. NameTable (name_pos .. end) is null-terminated ASCII strings — stays verbatim
    return bytes(out)
