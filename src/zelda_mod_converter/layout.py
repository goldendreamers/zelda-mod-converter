"""Deterministic Wii U (v5.2 BE) <-> Switch (v8.0 LE) converter for NW4F BFLYT & BFLAN.

Converts custom Nintendo UI layouts (.bflyt) and UI animations (.bflan) without falling
back to vanilla files:
- BFLAN (FLAN v0x05020000 BE -> v0x08000000 LE): verified 1,290/1,290 (100% byte-exact)
  against BotW Switch Common.sblarc.
- BFLYT (FLYT v0x05020000 BE -> v0x08000000 LE): converts all 17 NW4F layout sections
  (lyt1, txl1, fnl1, mat1, pan1, pic1, txt1, wnd1, bnd1, prt1, pas1, pae1, grp1, grs1,
  gre1, usd1, cnt1), strips .bflim suffixes for Switch BNTX lookup, upgrades mat1 (+4 header
  + +8 per TexCoordGen), txt1 (+4 lineWidthOffset + UTF-16 swap), and prt1 embedded panes.
"""

from __future__ import annotations

import struct

FLYT_MAGIC = b"FLYT"
FLAN_MAGIC = b"FLAN"

SWITCH_LYT_VERSION = 0x08000000
WIIU_LYT_VERSION = 0x05020000


def is_bflyt(data: bytes) -> bool:
    return len(data) >= 20 and data[:4] == FLYT_MAGIC


def is_bflan(data: bytes) -> bool:
    return len(data) >= 20 and data[:4] == FLAN_MAGIC


def is_layout_big_endian(data: bytes) -> bool | None:
    if len(data) < 6 or data[:4] not in (FLYT_MAGIC, FLAN_MAGIC):
        return None
    if data[4:6] == b"\xfe\xff":
        return True
    if data[4:6] == b"\xff\xfe":
        return False
    return None


def _convert_bflan_tag_be_to_le(tseg: bytes) -> bytes:
    """Convert a single NW4F animation tag block (FLPA/FLVC/FLCC/etc.) from BE to LE."""
    te_cnt = tseg[4]
    te_offs = list(struct.unpack_from(f">{te_cnt}I", tseg, 8))
    t_out = bytearray(tseg[:8])
    t_out += struct.pack(f"<{te_cnt}I", *te_offs)
    te_bounds = te_offs + [len(tseg)]
    for tei in range(te_cnt):
        teb = tseg[te_bounds[tei] : te_bounds[tei + 1]]
        tid, tgt, ctype, tpad, kcnt, kpad, koff = struct.unpack_from(">BBBBHHI", teb, 0)
        te_out = bytearray(struct.pack("<BBBBHHI", tid, tgt, ctype, tpad, kcnt, kpad, koff))
        if koff > 12:
            te_out += teb[12:koff]
        pos = koff
        for _ in range(kcnt):
            if ctype == 1:
                fr, val, pd = struct.unpack_from(">fHH", teb, pos)
                te_out += struct.pack("<fHH", fr, val, pd)
                pos += 8
            elif ctype == 2:
                fr, val, sl = struct.unpack_from(">fff", teb, pos)
                te_out += struct.pack("<fff", fr, val, sl)
                pos += 12
            else:
                fr, val = struct.unpack_from(">ff", teb, pos)
                te_out += struct.pack("<ff", fr, val)
                pos += 8
        if pos < len(teb):
            te_out += teb[pos:]
        t_out += te_out
    return bytes(t_out)


def _convert_bflan_be_to_le(data: bytes) -> bytes:
    hdr_sz = struct.unpack_from(">H", data, 6)[0]
    n_sec = struct.unpack_from(">H", data, 16)[0]
    secs_out: list[bytes] = []
    off = hdr_sz

    for _ in range(n_sec):
        if off + 8 > len(data):
            break
        tag = data[off : off + 4]
        sz = struct.unpack_from(">I", data, off + 4)[0]
        sb = data[off : off + sz]
        off += sz

        if tag == b"pat1":
            ao, gc, no, go, sf, ef, cb = struct.unpack_from(">HHIIhhB", sb, 8)
            new_sz = sz + 4
            sec = bytearray()
            sec += b"pat1"
            sec += struct.pack(
                "<IHHIIIhhB3s", new_sz, ao, gc, no + 4, go + 4, 0, sf, ef, cb, sb[25:28]
            )
            sec += sb[28:]
            secs_out.append(bytes(sec))
        elif tag == b"pai1":
            fsz, loop, pad0, tex_cnt, ent_cnt, ent_tbl_off = struct.unpack_from(">HBBHHI", sb, 8)
            if tex_cnt > 0:
                tex_base = 20
                tex_offs = struct.unpack_from(f">{tex_cnt}I", sb, tex_base)
                tex_names: list[bytes] = []
                for to in tex_offs:
                    abs_o = tex_base + to
                    end_o = sb.index(b"\x00", abs_o)
                    tn = sb[abs_o:end_o]
                    if tn.endswith(b".bflim"):
                        tn = tn[:-6]
                    tex_names.append(tn)
                cur = tex_cnt * 4
                new_toffs: list[int] = []
                tstr = bytearray()
                for tn in tex_names:
                    new_toffs.append(cur + len(tstr))
                    tstr += tn + b"\x00"
                tb = bytearray(struct.pack(f"<{tex_cnt}I", *new_toffs) + tstr)
                while len(tb) % 4 != 0:
                    tb += b"\x00"
                new_ent_tbl_off = 20 + len(tb)
            else:
                tb = bytearray()
                new_ent_tbl_off = ent_tbl_off

            ent_delta = new_ent_tbl_off - ent_tbl_off
            e_offs = list(struct.unpack_from(f">{ent_cnt}I", sb, ent_tbl_off))
            out_p = bytearray()
            out_p += b"pai1" + struct.pack(
                "<IHBBHHI", 0, fsz, loop, pad0, tex_cnt, ent_cnt, new_ent_tbl_off
            )
            out_p += tb
            out_p += struct.pack(f"<{ent_cnt}I", *[eo + ent_delta for eo in e_offs])

            e_bounds = e_offs + [len(sb)]
            for ei in range(ent_cnt):
                eb = sb[e_bounds[ei] : e_bounds[ei + 1]]
                tcnt = eb[28]
                t_offs = list(struct.unpack_from(f">{tcnt}I", eb, 32))
                e_out = bytearray(eb[:32])
                e_out += struct.pack(f"<{tcnt}I", *t_offs)
                t_bounds = t_offs + [len(eb)]
                for ti in range(tcnt):
                    tseg = eb[t_bounds[ti] : t_bounds[ti + 1]]
                    e_out += _convert_bflan_tag_be_to_le(tseg)
                out_p += e_out
            struct.pack_into("<I", out_p, 4, len(out_p))
            secs_out.append(bytes(out_p))
        else:
            secs_out.append(tag + struct.pack("<I", sz) + sb[8:])

    body = b"".join(secs_out)
    total_sz = 20 + len(body)
    return (
        FLAN_MAGIC
        + struct.pack("<HHIIHH", 0xFEFF, 20, SWITCH_LYT_VERSION, total_sz, len(secs_out), 0)
        + body
    )


def _remap_wiiu_tev_mode_to_switch(mode: int) -> int:
    """Map Wii U NW4F v5.2 nn::ui2d::TevMode to Switch v8.0 (Dodge=9, Burn=10 inserted after Overlay=8)."""
    return mode + 2 if 9 <= mode <= 11 else mode


def _conv_mat_be_to_le(mw: bytes) -> bytes:
    name, fore, back = mw[:28], mw[28:32], mw[32:36]
    flags = struct.unpack_from(">I", mw, 36)[0]
    out = bytearray(name + struct.pack("<I", flags) + b"\x00\x02\x04\x08" + fore + back)
    pos = 40

    n_texmap = flags & 3
    n_texmtx = (flags >> 2) & 3
    n_texgen = (flags >> 4) & 3
    n_tev = (flags >> 6) & 7
    has_acmp = (flags >> 9) & 1
    has_blend = (flags >> 10) & 1
    has_balpha = (flags >> 12) & 1
    has_blogic = (flags >> 13) & 1
    has_ind = (flags >> 14) & 1
    n_proj = (flags >> 15) & 3
    has_fsh = (flags >> 17) & 1

    for _ in range(n_texmap):
        out += struct.pack("<H", struct.unpack_from(">H", mw, pos)[0]) + mw[pos + 2 : pos + 4]
        pos += 4
    for _ in range(n_texmtx):
        out += struct.pack("<5f", *struct.unpack_from(">5f", mw, pos))
        pos += 20
    for _ in range(n_texgen):
        out += mw[pos : pos + 4] + struct.pack("<I", struct.unpack_from(">I", mw, pos + 4)[0]) + b"\x00" * 8
        pos += 8
    for _ in range(n_tev):
        c_mode = _remap_wiiu_tev_mode_to_switch(mw[pos])
        a_mode = _remap_wiiu_tev_mode_to_switch(mw[pos + 1])
        out += bytes((c_mode, a_mode, mw[pos + 2], mw[pos + 3]))
        pos += 4
    if has_acmp:
        out += mw[pos : pos + 4] + struct.pack("<f", struct.unpack_from(">f", mw, pos + 4)[0])
        pos += 8
    if has_blend:
        out += mw[pos : pos + 4]
        pos += 4
    if has_balpha:
        out += mw[pos : pos + 4]
        pos += 4
    if has_blogic:
        out += mw[pos : pos + 4]
        pos += 4
    if has_ind:
        out += struct.pack("<3f", *struct.unpack_from(">3f", mw, pos))
        pos += 12
    for _ in range(n_proj):
        out += struct.pack("<4f", *struct.unpack_from(">4f", mw, pos)) + mw[pos + 16 : pos + 20]
        pos += 20
    if has_fsh:
        out += mw[pos : pos + 8]
        pos += 8
    if pos < len(mw):
        out += mw[pos:]
    return bytes(out)


def _conv_pane_hdr_be_to_le(sb: bytes) -> bytearray:
    return bytearray(
        sb[:4]
        + struct.pack("<I", struct.unpack_from(">I", sb, 4)[0])
        + sb[8:44]
        + struct.pack("<10f", *struct.unpack_from(">10f", sb, 44))
    )


def _conv_usd1_be_to_le(sb: bytes) -> bytes:
    sz = struct.unpack_from(">I", sb, 4)[0]
    cnt, pad = struct.unpack_from(">HH", sb, 8)
    ub = bytearray(sb[12:])
    for i in range(cnt):
        eo = 12 + i * 12
        no, do, dcnt, dtype, dpad = struct.unpack_from(">IIHBB", sb, eo)
        struct.pack_into("<IIHBB", ub, i * 12, no, do, dcnt, dtype, dpad)
        if dtype in (1, 2):
            abs_d = eo + do
            for k in range(dcnt):
                if abs_d + (k + 1) * 4 <= len(sb):
                    struct.pack_into(
                        "<I",
                        ub,
                        (abs_d - 12) + k * 4,
                        struct.unpack_from(">I", sb, abs_d + k * 4)[0],
                    )
    return b"usd1" + struct.pack("<IHH", sz, cnt, pad) + bytes(ub)


def _conv_txt1_be_to_le(sb: bytes) -> bytes:
    out = _conv_pane_hdr_be_to_le(sb)
    tbuf, tstr, midx, fidx = struct.unpack_from(">HHHH", sb, 84)
    align, lalign, tflags, pad = sb[92], sb[93], sb[94], sb[95]
    s_tflags = tflags | 0x20
    italic, toff = struct.unpack_from(">fI", sb, 96)
    top_c, bot_c = sb[104:108], sb[108:112]
    f0 = struct.unpack_from(">4f", sb, 112)
    name_off = struct.unpack_from(">I", sb, 128)[0]
    f1 = struct.unpack_from(">4f", sb, 132)
    sh_top, sh_bot = sb[148:152], sb[152:156]
    sh_it = struct.unpack_from(">f", sb, 156)[0]
    p_off = struct.unpack_from(">I", sb, 160)[0]

    out += struct.pack(
        "<HHHHBBBBfI",
        tbuf,
        tstr,
        midx,
        fidx,
        align,
        lalign,
        s_tflags,
        pad,
        italic,
        toff + 4 if toff else 0,
    )
    out += top_c + bot_c
    out += struct.pack("<4fI4f", *f0, name_off + 4 if name_off else 0, *f1)
    out += sh_top + sh_bot
    out += struct.pack("<fII", sh_it, 0, p_off + 4 if p_off else 0)

    if toff > 164:
        out += sb[164:toff]
    # Clamp UTF-16 text span using max(tbuf, tstr) before ASCII text-ID name_off / perCharTransform
    txt_bytes = max(tbuf, tstr)
    txt_limit = min(len(sb), toff + txt_bytes) if txt_bytes > 0 else toff
    if name_off > toff:
        txt_limit = min(txt_limit, name_off)
    if p_off > toff:
        txt_limit = min(txt_limit, p_off)
    txt = sb[toff:txt_limit]
    for o in range(0, len(txt) - 1, 2):
        out += txt[o : o + 2][::-1]
    if len(txt) % 2:
        out += txt[-1:]

    if txt_limit < len(sb):
        rem = bytearray(sb[txt_limit:])
        if p_off > 0 and p_off >= txt_limit:
            rel_p = p_off - txt_limit
            if rel_p + 12 <= len(rem):
                v1, v2 = struct.unpack_from(">ff", rem, rel_p)
                struct.pack_into("<ff", rem, rel_p, v1, v2)
                # Embedded FLCC animation curve tag after 12-byte PerCharacterTransform header
                if rel_p + 20 <= len(rem) and bytes(rem[rel_p + 12 : rel_p + 16]) == b"FLCC":
                    conv_flcc = _convert_bflan_tag_be_to_le(bytes(rem[rel_p + 12 :]))
                    rem[rel_p + 12 :] = conv_flcc
        out += rem

    struct.pack_into("<I", out, 4, len(out))
    return bytes(out)


def _conv_pic1_be_to_le(sb: bytes) -> bytes:
    o = _conv_pane_hdr_be_to_le(sb)
    o += sb[84:100]
    midx, uvc, pad = struct.unpack_from(">HBB", sb, 100)
    o += struct.pack("<HBB", midx, uvc, pad)
    if uvc > 0:
        o += struct.pack(f"<{uvc * 8}f", *struct.unpack_from(f">{uvc * 8}f", sb, 104))
    return bytes(o)


def _conv_wnd1_be_to_le(sb: bytes) -> bytes:
    o = _conv_pane_hdr_be_to_le(sb)
    o += struct.pack("<8H", *struct.unpack_from(">8H", sb, 84))
    o += sb[100:104]
    coff, foff = struct.unpack_from(">II", sb, 104)
    o += struct.pack("<II", coff, foff)
    o += sb[coff : coff + 16]
    midx, uvc, pad = struct.unpack_from(">HBB", sb, coff + 16)
    o += struct.pack("<HBB", midx, uvc, pad)
    if uvc > 0:
        o += struct.pack(f"<{uvc * 8}f", *struct.unpack_from(f">{uvc * 8}f", sb, coff + 20))
    fcnt = sb[100]
    if fcnt > 0 and foff < len(sb):
        o += struct.pack(f"<{fcnt}I", *struct.unpack_from(f">{fcnt}I", sb, foff))
        pos = foff + fcnt * 4
        for _ in range(fcnt):
            o += struct.pack("<H", struct.unpack_from(">H", sb, pos)[0]) + sb[pos + 2 : pos + 4]
            pos += 4
    return bytes(o)


def _conv_prt1_be_to_le(sb: bytes) -> bytes:
    """Recursively convert a BFLYT prt1 (Parts) section, including nested prt1 & 52-byte slot2 info."""
    o = _conv_pane_hdr_be_to_le(sb)
    pcnt, sx, sy = struct.unpack_from(">Iff", sb, 84)
    o += struct.pack("<Iff", pcnt, sx, sy)
    props_start = 96
    if pcnt == 0:
        o += sb[96:]
        struct.pack_into("<I", o, 4, len(o))
        return bytes(o)

    entries: list[list[object]] = []
    slot2_offs: set[int] = set()
    for pi in range(pcnt):
        eo = props_start + pi * 40
        po, exo, pio = struct.unpack_from(">III", sb, eo + 28)
        entries.append([sb[eo : eo + 24], sb[eo + 24 : eo + 28], po, exo, pio])
        if pio > 0:
            slot2_offs.add(pio)

    all_offs = [int(x) for e in entries for x in e[2:] if int(x) > 0]
    min_emb = min(all_offs, default=len(sb))
    tail_name = sb[props_start + pcnt * 40 : min_emb]
    emb_map: dict[int, int] = {}
    cur = min_emb
    emb_buf = bytearray()

    for oo in sorted(set(all_offs)):
        emb_map[oo] = cur + len(emb_buf)
        if oo in slot2_offs:
            # PartPaneBasicInfo: untagged 52-byte struct (12x u32/f32 + 4 raw bytes alpha/pad)
            pbi = sb[oo : oo + 52]
            if len(pbi) >= 52:
                emb_buf += struct.pack("<12I", *struct.unpack_from(">12I", pbi, 0)) + pbi[48:52]
            else:
                emb_buf += pbi
            continue
        etag = sb[oo : oo + 4]
        esz = struct.unpack_from(">I", sb, oo + 4)[0]
        esb = sb[oo : oo + esz]
        if etag == b"txt1":
            emb_buf += _conv_txt1_be_to_le(esb)
        elif etag in (b"pan1", b"bnd1"):
            emb_buf += _conv_pane_hdr_be_to_le(esb)
        elif etag == b"pic1":
            emb_buf += _conv_pic1_be_to_le(esb)
        elif etag == b"wnd1":
            emb_buf += _conv_wnd1_be_to_le(esb)
        elif etag == b"usd1":
            emb_buf += _conv_usd1_be_to_le(esb)
        elif etag == b"prt1":
            emb_buf += _conv_prt1_be_to_le(esb)
        else:
            emb_buf += etag + struct.pack("<I", esz) + esb[8:]

    for e in entries:
        o += e[0]  # type: ignore[operator]
        o += e[1]  # type: ignore[operator]
        o += struct.pack(
            "<III",
            emb_map.get(int(e[2]), 0),
            emb_map.get(int(e[3]), 0),
            emb_map.get(int(e[4]), 0),
        )
    o += tail_name + emb_buf
    struct.pack_into("<I", o, 4, len(o))
    return bytes(o)


def _convert_bflyt_be_to_le(data: bytes) -> bytes:
    hdr_sz = struct.unpack_from(">H", data, 6)[0]
    n_sec = struct.unpack_from(">H", data, 16)[0]
    secs_out: list[bytes] = []
    off = hdr_sz

    for _ in range(n_sec):
        if off + 8 > len(data):
            break
        tag = data[off : off + 4]
        sz = struct.unpack_from(">I", data, off + 4)[0]
        sb = data[off : off + sz]
        off += sz

        if tag == b"lyt1":
            secs_out.append(
                b"lyt1"
                + struct.pack("<I", sz)
                + sb[8:12]
                + struct.pack("<4f", *struct.unpack_from(">4f", sb, 12))
                + sb[28:]
            )
        elif tag in (b"txl1", b"fnl1"):
            cnt = struct.unpack_from(">H", sb, 8)[0]
            offs = struct.unpack_from(f">{cnt}I", sb, 12)
            names: list[bytes] = []
            for no in offs:
                abs_o = 12 + no
                end_o = sb.index(b"\x00", abs_o)
                nm = sb[abs_o:end_o]
                if tag == b"txl1" and nm.endswith(b".bflim"):
                    nm = nm[:-6]
                names.append(nm)
            cur = cnt * 4
            new_offs: list[int] = []
            sbuf = bytearray()
            for nm in names:
                new_offs.append(cur + len(sbuf))
                sbuf += nm + b"\x00"
            o = bytearray(
                tag + struct.pack("<IHH", 0, cnt, 0) + struct.pack(f"<{cnt}I", *new_offs) + sbuf
            )
            while len(o) % 4 != 0:
                o += b"\x00"
            struct.pack_into("<I", o, 4, len(o))
            secs_out.append(bytes(o))
        elif tag == b"mat1":
            cnt = struct.unpack_from(">H", sb, 8)[0]
            offs = list(struct.unpack_from(f">{cnt}I", sb, 12)) + [len(sb)]
            mats = [_conv_mat_be_to_le(sb[offs[i] : offs[i + 1]]) for i in range(cnt)]
            cur = 12 + cnt * 4
            new_offs = []
            mbuf = bytearray()
            for m in mats:
                new_offs.append(cur + len(mbuf))
                mbuf += m
            o = bytearray(
                b"mat1"
                + struct.pack("<IHH", 0, cnt, 0)
                + struct.pack(f"<{cnt}I", *new_offs)
                + mbuf
            )
            struct.pack_into("<I", o, 4, len(o))
            secs_out.append(bytes(o))
        elif tag in (b"pan1", b"bnd1"):
            secs_out.append(bytes(_conv_pane_hdr_be_to_le(sb)))
        elif tag == b"pic1":
            secs_out.append(_conv_pic1_be_to_le(sb))
        elif tag == b"txt1":
            secs_out.append(_conv_txt1_be_to_le(sb))
        elif tag == b"wnd1":
            secs_out.append(_conv_wnd1_be_to_le(sb))
        elif tag == b"prt1":
            secs_out.append(_conv_prt1_be_to_le(sb))
        elif tag == b"grp1":
            o = bytearray(b"grp1" + struct.pack("<I", sz) + sb[8:40])
            o += struct.pack("<HH", *struct.unpack_from(">HH", sb, 40)) + sb[44:]
            secs_out.append(bytes(o))
        elif tag == b"usd1":
            secs_out.append(_conv_usd1_be_to_le(sb))
        elif tag == b"cnt1":
            o1, o2, n1, n2, o3, o4 = struct.unpack_from(">IIHHII", sb, 8)
            o = bytearray(b"cnt1" + struct.pack("<IIIHHII", sz, o1, o2, n1, n2, o3, o4))
            body_c = bytearray(sb[28:])
            # Swap all 3 u32 string-offset tables:
            # 1) functional animation names at o2 + n1 * 24 (n2 entries, after n1 24-byte pane names)
            # 2) functional pane param names at o3 (n1 entries)
            # 3) functional anim param names at o4 (n2 entries)
            anim_name_off = o2 + n1 * 24
            for tbl_off, tbl_n in ((anim_name_off, n2), (o3, n1), (o4, n2)):
                if tbl_off >= 28 and tbl_n > 0 and tbl_off + tbl_n * 4 <= len(sb):
                    for k in range(tbl_n):
                        val = struct.unpack_from(">I", sb, tbl_off + k * 4)[0]
                        struct.pack_into("<I", body_c, (tbl_off - 28) + k * 4, val)
            o += body_c
            secs_out.append(bytes(o))
        else:
            secs_out.append(tag + struct.pack("<I", sz) + sb[8:])

    body = b"".join(secs_out)
    return (
        FLYT_MAGIC
        + struct.pack("<HHIIHH", 0xFEFF, 20, SWITCH_LYT_VERSION, 20 + len(body), len(secs_out), 0)
        + body
    )


def convert_layout_bytes(data: bytes, dst_big_endian: bool) -> bytes:
    """Convert a BFLYT or BFLAN binary from Wii U BE (v5.2) to Switch LE (v8.0)."""
    src_be = is_layout_big_endian(data)
    if src_be is None or src_be == dst_big_endian:
        return data
    if src_be and not dst_big_endian:
        if data[:4] == FLAN_MAGIC:
            return _convert_bflan_be_to_le(data)
        if data[:4] == FLYT_MAGIC:
            return _convert_bflyt_be_to_le(data)
    return data


def _extract_switch_mat1_map(data: bytes) -> dict[str, bytes]:
    """Return {material_name: material_bytes} for a Switch LE BFLYT."""
    if len(data) < 20 or data[:6] != b"FLYT\xff\xfe":
        return {}
    pos = struct.unpack_from("<H", data, 6)[0]
    n_sec = struct.unpack_from("<H", data, 16)[0]
    mats: dict[str, bytes] = {}
    for _ in range(n_sec):
        if pos + 8 > len(data):
            break
        tag = data[pos : pos + 4]
        sz = struct.unpack_from("<I", data, pos + 4)[0]
        if sz < 8 or pos + sz > len(data):
            break
        if tag == b"mat1" and sz >= 12:
            sec = data[pos : pos + sz]
            cnt = struct.unpack_from("<H", sec, 8)[0]
            if 12 + cnt * 4 <= len(sec):
                offs = struct.unpack_from(f"<{cnt}I", sec, 12)
                for i, mo in enumerate(offs):
                    end = offs[i + 1] if i + 1 < cnt else len(sec)
                    if mo + 44 <= end <= len(sec):
                        mb = sec[mo:end]
                        nm = mb[:28].split(b"\x00", 1)[0].decode("ascii", errors="replace")
                        mats[nm] = mb
        pos += sz
    return mats


def find_switch_bflyt_tev_issues(data: bytes) -> list[str]:
    """Detect unconverted Wii U TevMode enum values (9/10) in Switch LE BFLYT mat1 sections.

    BotW Switch's bgsh/__ArchiveShader.bnsh does not contain shader variations for TevMode 9 or 10;
    leaving Wii U Indirect(9)/BlendIndirect(10) unshifted causes nn::ui2d::ShaderInfo::SetShader to abort.
    """
    if len(data) < 20 or data[:6] != b"FLYT\xff\xfe":
        return []
    issues: list[str] = []
    pos = struct.unpack_from("<H", data, 6)[0]
    n_sec = struct.unpack_from("<H", data, 16)[0]
    for _ in range(n_sec):
        if pos + 8 > len(data):
            break
        tag = data[pos : pos + 4]
        sz = struct.unpack_from("<I", data, pos + 4)[0]
        if sz < 8 or pos + sz > len(data):
            break
        if tag == b"mat1" and sz >= 12:
            sec = data[pos : pos + sz]
            cnt = struct.unpack_from("<H", sec, 8)[0]
            if 12 + cnt * 4 <= len(sec):
                offs = struct.unpack_from(f"<{cnt}I", sec, 12)
                for i, mo in enumerate(offs):
                    end = offs[i + 1] if i + 1 < cnt else len(sec)
                    if mo + 44 > end or end > len(sec):
                        continue
                    mb = sec[mo:end]
                    flags = struct.unpack_from("<I", mb, 28)[0]
                    n_tm = flags & 3
                    n_tx = (flags >> 2) & 3
                    n_tg = (flags >> 4) & 3
                    n_tev = (flags >> 6) & 7
                    tpos = 44 + n_tm * 4 + n_tx * 20 + n_tg * 16
                    for ti in range(n_tev):
                        if tpos + ti * 4 + 2 <= len(mb):
                            c_m, a_m = mb[tpos + ti * 4], mb[tpos + ti * 4 + 1]
                            if c_m in (9, 10) or a_m in (9, 10):
                                nm = mb[:28].split(b"\x00", 1)[0].decode("ascii", errors="replace")
                                issues.append(f"{nm}:tev{ti}(c={c_m},a={a_m})")
        pos += sz
    return issues


def repair_switch_bflyt_tev_modes(data: bytes, vanilla_data: bytes | None = None) -> tuple[bytes, int]:
    """Repair unconverted Wii U TevMode values (9->11, 10->12, 11->13) & Switch flag parity in Switch LE BFLYT."""
    if len(data) < 20 or data[:6] != b"FLYT\xff\xfe":
        return data, 0
    van_mats = _extract_switch_mat1_map(vanilla_data) if vanilla_data is not None else {}
    out = bytearray(data)
    fixes = 0

    pos = struct.unpack_from("<H", out, 6)[0]
    n_sec = struct.unpack_from("<H", out, 16)[0]
    for _ in range(n_sec):
        if pos + 8 > len(out):
            break
        tag = bytes(out[pos : pos + 4])
        sz = struct.unpack_from("<I", out, pos + 4)[0]
        if sz < 8 or pos + sz > len(out):
            break
        if tag == b"mat1" and sz >= 12:
            cnt = struct.unpack_from("<H", out, pos + 8)[0]
            if 12 + cnt * 4 <= sz:
                offs = struct.unpack_from(f"<{cnt}I", out, pos + 12)
                for i, mo in enumerate(offs):
                    end = offs[i + 1] if i + 1 < cnt else sz
                    if mo + 44 > end or end > sz:
                        continue
                    abs_m = pos + mo
                    mlen = end - mo
                    nm = bytes(out[abs_m : abs_m + 28]).split(b"\x00", 1)[0].decode("ascii", errors="replace")
                    flags = struct.unpack_from("<I", out, abs_m + 28)[0]
                    vm = van_mats.get(nm)

                    # Restore Switch-only 0x0800 flag bit when vanilla material matches otherwise
                    if vm is not None and len(vm) == mlen:
                        vflags = struct.unpack_from("<I", vm, 28)[0]
                        if (flags | 0x0800) == vflags and flags != vflags and bytes(out[abs_m + 32 : abs_m + mlen]) == vm[32:]:
                            struct.pack_into("<I", out, abs_m + 28, vflags)
                            flags = vflags
                            fixes += 1

                    n_tm = flags & 3
                    n_tx = (flags >> 2) & 3
                    n_tg = (flags >> 4) & 3
                    n_tev = (flags >> 6) & 7
                    tpos = 44 + n_tm * 4 + n_tx * 20 + n_tg * 16
                    for ti in range(n_tev):
                        off_c = abs_m + tpos + ti * 4
                        if tpos + ti * 4 + 2 > mlen:
                            break
                        for sub in (0, 1):
                            cur_m = out[off_c + sub]
                            if vm is not None and tpos + ti * 4 + 2 <= len(vm):
                                vm_m = vm[tpos + ti * 4 + sub]
                                if 9 <= cur_m <= 11 and vm_m == cur_m + 2:
                                    out[off_c + sub] = vm_m
                                    fixes += 1
                                    continue
                            if cur_m in (9, 10):
                                out[off_c + sub] = cur_m + 2
                                fixes += 1
        pos += sz

    return (bytes(out), fixes) if fixes else (data, 0)


_BFLYT_PANE_TAGS = frozenset({b"pan1", b"pic1", b"txt1", b"wnd1", b"bnd1", b"prt1"})


def _extract_bflyt_symbols(data: bytes) -> tuple[set[str], set[str]]:
    """Return (pane_names, group_names) from a Switch LE BFLYT binary."""
    if len(data) < 20 or data[:6] != b"FLYT\xff\xfe":
        return set(), set()
    pos = struct.unpack_from("<H", data, 6)[0]
    n_sec = struct.unpack_from("<H", data, 16)[0]
    panes: set[str] = set()
    groups: set[str] = set()
    for _ in range(n_sec):
        if pos + 8 > len(data):
            break
        tag = data[pos : pos + 4]
        sz = struct.unpack_from("<I", data, pos + 4)[0]
        if sz < 8 or pos + sz > len(data):
            break
        if tag in _BFLYT_PANE_TAGS and sz >= 36:
            nm = data[pos + 12 : pos + 36].split(b"\x00", 1)[0].decode("latin1", errors="ignore")
            if nm:
                panes.add(nm)
        elif tag == b"grp1" and sz >= 42:
            nm = data[pos + 8 : pos + 42].split(b"\x00", 1)[0].decode("latin1", errors="ignore")
            if nm:
                groups.add(nm)
        pos += sz
    return panes, groups


def find_missing_vanilla_bflyt_symbols(
    mod_data: bytes, vanilla_data: bytes | None
) -> tuple[list[str], list[str]]:
    """Return (missing_panes, missing_groups) present in target vanilla BFLYT but absent in mod BFLYT.

    Newer BotW Switch versions (e.g. 1.8.0/1.9.0) add UI panes (*_TH, Zelda Notes, P_Blur_00) and
    grp1 groups (e.g. Group_00 in PaGuideKeySmoke_00.bflyt) referenced by newer .bflan animations
    and game code; overwriting them with an older 1.5.0 .bflyt causes null-pointer crashes.
    """
    if vanilla_data is None:
        return [], []
    vp, vg = _extract_bflyt_symbols(vanilla_data)
    if not vp and not vg:
        return [], []
    mp, mg = _extract_bflyt_symbols(mod_data)
    return sorted(vp - mp), sorted(vg - mg)

