"""Unit tests for audio_cfg, xlnk, layout (BFLYT/BFLAN), ptcl (EFTB->VFXB), and code_patch."""

from __future__ import annotations

import struct
from pathlib import Path

from zelda_mod_converter.audio_cfg import convert_audio_cfg_bytes, is_audio_cfg_big_endian
from zelda_mod_converter.code_patch import (
    BOTW_SWITCH_150_NSOBID,
    translate_cemu_patches_to_switch_pchtxt,
)
from zelda_mod_converter.layout import convert_layout_bytes, is_layout_big_endian
from zelda_mod_converter.ptcl import _parse_esta_tree, convert_eftb_to_vfxb, is_vfxb
from zelda_mod_converter.xlnk import convert_xlnk_bytes, is_xlnk_big_endian


def test_audio_cfg_roundtrip_all_four_magics() -> None:
    # AACL: magic + bom + ver + 3x u32
    aacl_be = b"AACL" + struct.pack(">HHfff", 0xFEFF, 2, 761.0, 761.0, 0.0)
    aacl_le = convert_audio_cfg_bytes(aacl_be, dst_big_endian=False)
    assert is_audio_cfg_big_endian(aacl_le) is False
    assert aacl_le == b"AACL" + struct.pack("<HHfff", 0xFEFF, 2, 761.0, 761.0, 0.0)
    assert convert_audio_cfg_bytes(aacl_le, dst_big_endian=True) == aacl_be

    # AROC
    aroc_be = b"AROC" + struct.pack(">HHIfI", 0xFEFF, 2, 1, 90.0, 1)
    aroc_le = convert_audio_cfg_bytes(aroc_be, dst_big_endian=False)
    assert aroc_le == b"AROC" + struct.pack("<HHIfI", 0xFEFF, 2, 1, 90.0, 1)

    # AATN with ASCII string table preserved verbatim
    aatn_be = b"AATN" + struct.pack(">HHIII", 0xFEFF, 1, 20, 0, 16) + b"Cmn_Test\x00\x00\x00\x00"
    aatn_le = convert_audio_cfg_bytes(aatn_be, dst_big_endian=False)
    assert aatn_le == b"AATN" + struct.pack("<HHIII", 0xFEFF, 1, 20, 0, 16) + b"Cmn_Test\x00\x00\x00\x00"

    # AGST with TREE + GRP  + STRG
    tree_be = b"TREE" + struct.pack(">II", 12, 7)
    grp_be = b"GRP " + struct.pack(">II", 12, 42)
    strg_be = b"STRG" + struct.pack(">I", 12) + b"Default\x00"
    agst_be = b"AGST" + struct.pack(">HHIIII", 0xFEFF, 2, 24 + len(tree_be) + len(grp_be) + len(strg_be), 24, 36, 48) + tree_be + grp_be + strg_be
    agst_le = convert_audio_cfg_bytes(agst_be, dst_big_endian=False)
    assert is_audio_cfg_big_endian(agst_le) is False
    assert agst_le.endswith(b"Default\x00")
    assert convert_audio_cfg_bytes(agst_le, dst_big_endian=True) == agst_be


def test_xlnk_be_to_le_minimal_roundtrip() -> None:
    # Build minimal valid XLNK with 1 user, 1 asset param (u64 mask + 1 u32), 1 curve, 1 switch cond, name table
    # Header: 0x48 bytes
    num_user = 1
    pdt_off = 0x48 + num_user * 8  # 0x50
    pdt_str_body = b"\x00Alpha\x00\x00"
    pdt_body = struct.pack(">5I", 20 + 12 + len(pdt_str_body), 1, 0, 0, 0) + struct.pack(">3I", 1, 0, 0) + pdt_str_body
    pdt_end = pdt_off + len(pdt_body)

    # 1 AssetParam: u64 mask=1 + 1 u32=0x12345678
    ap_body = struct.pack(">QI", 1, 0x12345678)
    trig_ovr_pos = pdt_end + len(ap_body)
    loc_prop_pos = trig_ovr_pos
    # 1 curve (20 B) + 0 points
    curve_body = struct.pack(">HHHHIIHH", 0, 2, 0, 0, 1, 0, 4, 0)
    ex_region_pos = loc_prop_pos + len(curve_body)
    user_pos = ex_region_pos
    # Minimal ResUserHeader (0x30) + 1 userParam (4 B) + 0 localProp + 0 callTable
    user_body = struct.pack(">12I", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x34) + struct.pack(">I", 99)
    cond_pos = user_pos + len(user_body)
    # 1 Switch condition (20 B) + 1 Random condition (8 B)
    cond_body = struct.pack(">IIIIhBB", 0, 2, 0, 5, -1, 0, 1) + struct.pack(">If", 1, 0.5)
    name_pos = cond_pos + len(cond_body)
    name_body = b"\x00TestUser\x00\x00\x00"
    total_sz = name_pos + len(name_body)

    hdr = b"XLNK" + struct.pack(
        ">17I",
        total_sz, 30, 1, 1, 0,
        trig_ovr_pos, loc_prop_pos, 0, 0,
        0, 0, 1, 0, ex_region_pos,
        num_user, cond_pos, name_pos,
    )
    user_tbl = struct.pack(">II", 0xAABBCCDD, user_pos)
    xlnk_be = hdr + user_tbl + pdt_body + ap_body + curve_body + user_body + cond_body + name_body
    assert len(xlnk_be) == total_sz
    assert is_xlnk_big_endian(xlnk_be) is True

    xlnk_le = convert_xlnk_bytes(xlnk_be, dst_big_endian=False)
    assert is_xlnk_big_endian(xlnk_le) is False
    # Verify u64 AssetParam mask and Switch condition s16/u8/u8
    assert struct.unpack_from("<QI", xlnk_le, pdt_end) == (1, 0x12345678)
    assert struct.unpack_from("<IIIIhBB", xlnk_le, cond_pos) == (0, 2, 0, 5, -1, 0, 1)
    assert xlnk_le[name_pos:] == name_body
    # Roundtrip back to BE must be byte-exact
    assert convert_xlnk_bytes(xlnk_le, dst_big_endian=True) == xlnk_be


def test_layout_bflyt_and_bflan_be_to_le() -> None:
    # Minimal BFLAN (pat1 + empty pai1)
    pat1 = b"pat1" + struct.pack(">IHHIIhhB3s", 36, 0, 1, 28, 32, -10, 0, 0, b"\x00\x00\x00") + b"In\x00\x00G1\x00\x00"
    pai1 = b"pai1" + struct.pack(">IHBBHHI", 20, 30, 0, 0, 0, 0, 20)
    flan_be = b"FLAN" + struct.pack(">HHIIHH", 0xFEFF, 20, 0x05020000, 20 + len(pat1) + len(pai1), 2, 0) + pat1 + pai1
    assert is_layout_big_endian(flan_be) is True
    flan_le = convert_layout_bytes(flan_be, dst_big_endian=False)
    assert is_layout_big_endian(flan_le) is False
    assert struct.unpack_from("<I", flan_le, 8)[0] == 0x08000000
    assert len(flan_le) == len(flan_be) + 4  # pat1 grew +4 bytes in v8.0

    # Minimal BFLYT (txl1 stripping .bflim + mat1 upgrading +4 header & +8 texCoordGen)
    s_tex = b"Icon_00.bflim\x00\x00\x00"
    txl1 = b"txl1" + struct.pack(">IHHI", 16 + len(s_tex), 1, 0, 4) + s_tex
    mat0 = (
        b"M_Test\x00" + b"\x00" * 21  # 28 B name
        + b"\x00\x00\x00\x00"  # fore
        + b"\xff\xff\xff\xff"  # back
        + struct.pack(">I", 0x00000015)  # 1 texmap, 1 texmtx, 1 texgen
        + struct.pack(">HBB", 0, 4, 4)  # texmap
        + struct.pack(">5f", 0.0, 0.0, 0.0, 1.0, 1.0)  # texmtx
        + b"\x00\x00\x00\x00" + struct.pack(">I", 0)  # texgen (8 B -> 16 B)
    )
    mat1 = b"mat1" + struct.pack(">IHHI", 16 + len(mat0), 1, 0, 16) + mat0
    flyt_be = b"FLYT" + struct.pack(">HHIIHH", 0xFEFF, 20, 0x05020000, 20 + len(txl1) + len(mat1), 2, 0) + txl1 + mat1
    flyt_le = convert_layout_bytes(flyt_be, dst_big_endian=False)
    assert is_layout_big_endian(flyt_le) is False
    assert b"Icon_00\x00" in flyt_le and b".bflim" not in flyt_le
    assert b"\x00\x02\x04\x08" in flyt_le

    # Verify cnt1 swaps all 3 u32 offset tables (anim names at o2+n1*24, pane params at o3, anim params at o4)
    # Header (28 B): cnt1, sz, o1=0x1c, o2=0x24, n1=1, n2=2, o3=0x44, o4=0x48
    o1, o2, n1, n2, o3, o4 = 0x1C, 0x24, 1, 2, 0x44, 0x48
    cnt_body = (
        b"Btn\x00\x00\x00\x00\x00"  # 0x1c..0x24 (control name)
        + b"P_Hit\x00" + b"\x00" * 18  # 0x24..0x3c (1x 24-byte functional pane name)
        + struct.pack(">II", 0x10, 0x18)  # 0x3c..0x44 (n2=2 anim name offsets!)
        + struct.pack(">I", 0x04)  # 0x44..0x48 (n1=1 pane param offset)
        + struct.pack(">II", 0x08, 0x0C)  # 0x48..0x50 (n2=2 anim param offsets)
    )
    cnt1_be = b"cnt1" + struct.pack(">IIIHHII", 28 + len(cnt_body), o1, o2, n1, n2, o3, o4) + cnt_body
    flyt_cnt_be = b"FLYT" + struct.pack(">HHIIHH", 0xFEFF, 20, 0x05020000, 20 + len(cnt1_be), 1, 0) + cnt1_be
    flyt_cnt_le = convert_layout_bytes(flyt_cnt_be, dst_big_endian=False)
    cnt_le = flyt_cnt_le[20:]
    assert struct.unpack_from("<II", cnt_le, 0x3C) == (0x10, 0x18)
    assert struct.unpack_from("<I", cnt_le, 0x44) == (0x04,)
    assert struct.unpack_from("<II", cnt_le, 0x48) == (0x08, 0x0C)

    # Verify nested prt1 inside prt1 + 52-byte untagged slot2 (PartPaneBasicInfo)
    inner_prt = (
        b"prt1"
        + struct.pack(">I", 108)
        + b"\x01\x00\xff\x00"
        + b"Pa_Inner\x00" + b"\x00" * 15
        + b"\x00" * 8
        + struct.pack(">10f", 0, 0, 0, 0, 0, 0, 1, 1, 10, 20)
        + struct.pack(">Iff", 0, 1.0, 1.0)
        + b"InnerLyt\x00\x00\x00\x00"
    )
    slot2_pbi = struct.pack(">10f", 0, 0, 0, 0, 0, 0, 1, 1, 120.0, 24.0) + struct.pack(">ff", 0.0, 0.0) + b"\xff\x00\x00\x00"
    # Outer prt1: 96 B hdr + 1x 40 B entry + 12 B layout name = 148 (0x94) -> inner_prt @ 0x94, slot2 @ 0x94 + 108 = 0x100
    outer_entry = b"Pa_Inner\x00" + b"\x00" * 15 + b"\x00\x00\x00\x00" + struct.pack(">III", 0x94, 0, 0x100)
    outer_name = b"OuterLyt\x00\x00\x00\x00"
    outer_sz = 96 + len(outer_entry) + len(outer_name) + len(inner_prt) + len(slot2_pbi)
    outer_prt = (
        b"prt1"
        + struct.pack(">I", outer_sz)
        + b"\x03\x00\xff\x02"
        + b"Pa_Outer\x00" + b"\x00" * 15
        + b"\x00" * 8
        + struct.pack(">10f", 0, 0, 0, 0, 0, 0, 1, 1, 100, 100)
        + struct.pack(">Iff", 1, 1.0, 1.0)
        + outer_entry
        + outer_name
        + inner_prt
        + slot2_pbi
    )
    flyt_prt_be = b"FLYT" + struct.pack(">HHIIHH", 0xFEFF, 20, 0x05020000, 20 + len(outer_prt), 1, 0) + outer_prt
    flyt_prt_le = convert_layout_bytes(flyt_prt_be, dst_big_endian=False)
    prt_le = flyt_prt_le[20:]
    assert len(prt_le) == outer_sz
    # Nested inner prt1 size/floats must be LE
    assert struct.unpack_from("<I", prt_le, 0x94 + 4)[0] == 108
    assert struct.unpack_from("<ff", prt_le, 0x94 + 76) == (10.0, 20.0)
    # 52-byte slot2 PartPaneBasicInfo floats must be LE and alpha byte preserved
    assert struct.unpack_from("<ff", prt_le, 0x100 + 32) == (120.0, 24.0)
    assert prt_le[0x100 + 48 : 0x100 + 52] == b"\xff\x00\x00\x00"


def test_ptcl_eftb_to_vfxb_preserves_custom_emtr_colors_and_page_alignment() -> None:
    # Build minimal synthetic Wii U EFTB + Switch vanilla VFXB pair with 1 ESET + 1 EMTR (2,696 B payload)
    em_w = bytearray(2696)
    em_w[0x10:0x15] = b"Head\x00"
    struct.pack_into(">3f", em_w, 0x3C0, 0.82, 0.26, 0.83)  # Custom purple RGB
    struct.pack_into(">Q", em_w, 0x8C8, 0x00000000F34929DE)  # Primitive GUID
    struct.pack_into(">Q", em_w, 0x9F8, 0x0000000062DA4AE3)  # Texture GUID

    # EFTB: 0x30 hdr + 0x20 ESTA + 0x80 ESET + 0x30 EMTR hdr (pads to 0x100) + 0xa88 payload
    emtr_blk_w = b"EMTR" + struct.pack(">IIIIIIHH", 0xAB8, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0x30, 0, 0, 1) + b"\x00" * 0x10 + bytes(em_w)
    eset_meta = b"\x00" * 0x10 + b"Beam_Test\x00" + b"\x00" * 0x46
    eset_blk_w = b"ESET" + struct.pack(">IIIIIIHH", 0x80 + len(emtr_blk_w), 0x80, 0xFFFFFFFF, 0xFFFFFFFF, 0x20, 0, 1, 1) + eset_meta + emtr_blk_w
    esta_blk_w = b"ESTA" + struct.pack(">IIIIIIHH", 0x20 + len(eset_blk_w), 0x20, 0x20 + len(eset_blk_w), 0xFFFFFFFF, 0x20, 0, 1, 1) + eset_blk_w
    eftb = b"EFTB" + struct.pack(">I", 0x14) + b"Game" + b"\x00" * 28 + struct.pack(">II", 0x01000204, 0) + esta_blk_w

    # Synthetic Switch vanilla VFXB with blue RGB, shader slots (8, -1, -1, 0, -1), and 0x1000-aligned GRTF/BNTX + GRSN/BNSH
    em_s = bytearray(2696)
    em_s[0x10:0x15] = b"Head\x00"
    struct.pack_into("<3f", em_s, 0x3C0, 0.2, 0.5, 0.9)
    struct.pack_into("<5I", em_s, 0x914, 8, 0xFFFFFFFF, 0xFFFFFFFF, 0, 0xFFFFFFFF)
    emtr_blk_s = b"EMTR" + struct.pack("<IIIIIIHH", 0xAA8, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0x20, 0, 0, 0) + bytes(em_s)
    eset_blk_s = b"ESET" + struct.pack("<IIIIIIHH", 0x80 + len(emtr_blk_s), 0x80, 0xFFFFFFFF, 0xFFFFFFFF, 0x20, 0, 1, 0) + eset_meta + emtr_blk_s
    esta_blk_s = b"ESTA" + struct.pack("<IIIIIIHH", 0x20 + len(eset_blk_s), 0x20, 0x20 + len(eset_blk_s), 0xFFFFFFFF, 0x20, 0, 1, 0) + eset_blk_s
    # Align GRTF payload (BNTX) to 0x1000
    grtf_start = 0x40 + len(esta_blk_s)
    bntx_pad = (0x1000 - ((grtf_start + 0x20) % 0x1000)) % 0x1000
    bntx_dt = 0x20 + bntx_pad
    bntx_payload = b"BNTX" + b"\x00" * 0xFC
    grtf_blk = b"GRTF" + struct.pack("<IIIIIIHH", len(bntx_payload), 0xFFFFFFFF, bntx_dt + len(bntx_payload), 0xFFFFFFFF, bntx_dt, 0, 0, 0) + b"\x00" * bntx_pad + bntx_payload
    grsn_start = grtf_start + len(grtf_blk)
    bnsh_pad = (0x1000 - ((grsn_start + 0x20) % 0x1000)) % 0x1000
    bnsh_dt = 0x20 + bnsh_pad
    bnsh_payload = b"BNSH" + b"\x00" * 0xFC
    grsn_blk = b"GRSN" + struct.pack("<IIIIIIHH", len(bnsh_payload), 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, bnsh_dt, 0, 0, 0) + b"\x00" * bnsh_pad + bnsh_payload
    tot_s = 0x40 + len(esta_blk_s) + len(grtf_blk) + len(grsn_blk)
    vfxb_hdr = b"VFXB    " + struct.pack("<IHBBIIHHI", 0x00140400, 0xFEFF, 12, 0x40, 0x20, 0, 0x40, 0, tot_s)[:24]
    # Pack exact 0x40 VFXB header
    vfxb_hdr = (
        b"VFXB    "
        + struct.pack("<IHBB", 0x00140400, 0xFEFF, 12, 0x40)
        + struct.pack("<IHHII", 0x20, 0, 0x40, 0, tot_s)
        + b"Game" + b"\x00" * 28
    )
    van_vfxb = vfxb_hdr + esta_blk_s + grtf_blk + grsn_blk

    conv = convert_eftb_to_vfxb(eftb, vanilla_vfxb=van_vfxb)
    assert is_vfxb(conv)
    assert struct.unpack_from("<I", conv, 0x1C)[0] == len(conv)
    assert conv.find(b"BNTX") % 0x1000 == 0
    assert conv.find(b"BNSH") % 0x1000 == 0
    parsed = _parse_esta_tree(conv, be=False, start=0x40)
    em_out = parsed[0].emtrs[0].payload
    r, g, b = struct.unpack_from("<3f", em_out, 0x3C0)
    assert abs(r - 0.82) < 1e-4 and abs(g - 0.26) < 1e-4 and abs(b - 0.83) < 1e-4
    # Preserved Switch shader variation index (8) & 64-bit GUIDs
    assert struct.unpack_from("<5I", em_out, 0x914) == (8, 0xFFFFFFFF, 0xFFFFFFFF, 0, 0xFFFFFFFF)
    assert struct.unpack_from("<Q", em_out, 0x8C8)[0] == 0xF34929DE
    assert struct.unpack_from("<Q", em_out, 0x9F8)[0] == 0x62DA4AE3


def test_code_patch_translates_cemu_patches_to_switch_pchtxt() -> None:
    cemu_patches = """
[BotW_InfiniteDurability]
moduleMatches = 0x6267BFD0
0x036AB28C = nop
0x0331A8C0 = li r3, 0
0x10275B38 = .float 65.0
0x02DEAD00 = blr
"""
    rep = translate_cemu_patches_to_switch_pchtxt(cemu_patches, mod_name="TestMod", target_version="1.5.0")
    assert rep.translated_hunks == 3
    assert rep.unmapped_hunks == 1
    assert f"@nsobid-{BOTW_SWITCH_150_NSOBID}" in rep.pchtxt_content
    assert "1F2003D5" in rep.pchtxt_content  # ARM64 nop
    assert "00008052" in rep.pchtxt_content  # ARM64 mov w0, #0
    assert "00008242" in rep.pchtxt_content  # 65.0f LE
    assert "0x02DEAD00" in rep.pchtxt_content


def test_bflyt_tev_mode_remap_repair_and_validator(tmp_path: Path) -> None:
    from zelda_mod_converter.layout import find_switch_bflyt_tev_issues, repair_switch_bflyt_tev_modes
    from zelda_mod_converter.models import Game, Platform
    from zelda_mod_converter.validator import validate_output_tree

    # Build a Wii U BE mat1 material with 2 TEV stages: Indirect (9) and EachIndirect (11)
    # flags: n_texmap=0, n_texmtx=0, n_texgen=0, n_tev=2 -> (2 << 6) = 0x80
    mat_be = (
        b"P_VisitMark_01\x00" + b"\x00" * 13
        + b"\x00\x00\x00\x00\xff\xff\xff\xff"
        + struct.pack(">I", 0x80)
        + bytes((9, 1, 0, 0, 11, 1, 0, 0))
    )
    mat1_be = b"mat1" + struct.pack(">IHH", 16 + len(mat_be), 1, 0) + struct.pack(">I", 16) + mat_be
    flyt_be = b"FLYT" + struct.pack(">HHIIHH", 0xFEFF, 20, 0x05020000, 20 + len(mat1_be), 1, 0) + mat1_be

    # 1) Wii U -> Switch conversion must shift TevMode 9->11 and 11->13
    flyt_le = convert_layout_bytes(flyt_be, dst_big_endian=False)
    assert not find_switch_bflyt_tev_issues(flyt_le)
    # Material payload starts at 20 + 16 = 36; TEV stages start at +44 -> offset 80
    assert flyt_le[80] == 11 and flyt_le[84] == 13

    # 2) Simulate a legacy Switch BFLYT still holding Wii U TevMode=9/11 -> validator must reject, repair must fix
    broken = bytearray(flyt_le)
    broken[80] = 9
    broken[84] = 11
    broken_bytes = bytes(broken)
    issues = find_switch_bflyt_tev_issues(broken_bytes)
    assert issues and "P_VisitMark_01:tev0(c=9,a=1)" in issues[0]

    # Validator catches broken BFLYT in Switch romfs
    bad_dir = tmp_path / "bad"
    (bad_dir / "romfs" / "Layout").mkdir(parents=True)
    (bad_dir / "romfs" / "Layout" / "AppMap_00.bflyt").write_bytes(broken_bytes)
    rep_bad = validate_output_tree(bad_dir, Game.BOTW, Platform.SWITCH)
    assert not rep_bad.passed
    assert any("TevMode" in i for i in rep_bad.issues)

    # Repair upgrades both 9->11 and (with vanilla ref) 11->13 so validator passes
    repaired, n_fixes = repair_switch_bflyt_tev_modes(broken_bytes, vanilla_data=flyt_le)
    assert n_fixes == 2
    assert repaired == flyt_le
    (bad_dir / "romfs" / "Layout" / "AppMap_00.bflyt").write_bytes(repaired)
    rep_ok = validate_output_tree(bad_dir, Game.BOTW, Platform.SWITCH)
    assert rep_ok.passed


def test_find_matching_vanilla_vfxb_selects_best_eset_donor(tmp_path: Path) -> None:
    """Custom-named Wii U .sesetlist files should match the vanilla Switch donor sharing the most ESET names."""
    import struct

    from zelda_mod_converter.ptcl import EFTB_MAGIC, VFXB_MAGIC, find_matching_vanilla_vfxb

    # Build a minimal big-endian EFTB with ESTA -> 2 ESETs ("DLC2_Bike_HeadLight", "DLC2_Bike_TailLamp")
    def _make_eset_be(name: str, has_next: bool) -> bytes:
        # 0x20-byte header + 0x60-byte payload (name at +0x30..+0x70) = 0x80 bytes
        blk_sz = 0x80
        nx_off = blk_sz if has_next else 0
        hdr = struct.pack(">4sIIIIIIHH", b"ESET", blk_sz, 0xFFFFFFFF, nx_off, 0, 0x20, 0, 0, 0)
        payload = b"\x00" * 0x10 + name.encode("ascii").ljust(0x40, b"\x00") + b"\x00" * 0x10
        return hdr + payload

    eset1 = _make_eset_be("DLC2_Bike_HeadLight", has_next=True)
    eset2 = _make_eset_be("DLC2_Bike_TailLamp", has_next=False)
    esta_hdr = struct.pack(">4sIIIIIIHH", b"ESTA", 0x20 + len(eset1) + len(eset2), 0x20, 0, 0, 0x20, 0, 2, 0)
    eftb = bytearray(0x30)
    eftb[0:4] = EFTB_MAGIC
    eftb_bytes = bytes(eftb) + esta_hdr + eset1 + eset2

    effect_dir = tmp_path / "Effect"
    effect_dir.mkdir()
    # Unrelated vanilla VFXB
    other_vfxb = VFXB_MAGIC + b"\x00" * 0x58 + b"SomeOtherEffect\x00"
    (effect_dir / "Other.sesetlist").write_bytes(other_vfxb)
    # Matching vanilla VFXB (GameROMBike)
    bike_vfxb = VFXB_MAGIC + b"\x00" * 0x58 + b"DLC2_Bike_HeadLight\x00DLC2_Bike_TailLamp\x00"
    (effect_dir / "GameROMBike.sesetlist").write_bytes(bike_vfxb)

    matched = find_matching_vanilla_vfxb(tmp_path, eftb_bytes)
    assert matched == bike_vfxb


def test_switch_190_forward_version_sarc_guards() -> None:
    """Older Switch 1.5.0 layouts/XLNK/M_UI/Player_Link must not crash newer 1.9.0 targets."""
    import struct
    import oead
    from zelda_mod_converter.converter import _sanitize_switch_sarc
    from zelda_mod_converter.layout import find_missing_vanilla_bflyt_symbols

    def _make_bflyt_le(panes: list[str], groups: list[str]) -> bytes:
        secs = bytearray()
        for nm in panes:
            secs += b"pan1" + struct.pack("<I", 40) + b"\x00" * 4 + nm.encode("latin1").ljust(24, b"\x00") + b"\x00" * 4
        for gn in groups:
            secs += b"grp1" + struct.pack("<I", 44) + gn.encode("latin1").ljust(34, b"\x00") + b"\x00\x00"
        hdr = b"FLYT\xff\xfe" + struct.pack("<HIIHH", 20, 0x08000000, 20 + len(secs), len(panes) + len(groups), 0)
        return hdr + bytes(secs)

    van_lyt = _make_bflyt_le(["T_Guide_00", "T_Guide_01"], ["RootGroup", "Group_00"])
    old_lyt = _make_bflyt_le(["T_Guide_00", "T_Guide_01"], ["RootGroup"])
    miss_p, miss_g = find_missing_vanilla_bflyt_symbols(old_lyt, van_lyt)
    assert miss_p == [] and miss_g == ["Group_00"]

    # Build vanilla 1.9.0 vs older 1.5.0 SARC containing BFLYT, bnsh, XLNK, and Player_Link.bgparamlist
    v_pio = oead.aamp.ParameterIO()
    m_pio = oead.aamp.ParameterIO()
    m_pio.lists[oead.aamp.Name(0xA4F6CB6C)] = oead.aamp.ParameterList()

    vw = oead.SarcWriter(endian=oead.Endianness.Little)
    vw.files["blyt/PaGuideKeySmoke_00.bflyt"] = van_lyt
    vw.files["bgsh/__ArchiveShader.bnsh"] = b"BNSH_190"
    vw.files["timg/__Combined.bntx"] = b"BNTX\x00\x00\x00\x00" + b"\x00" * 0x1C + struct.pack("<I", 927) + b"\x00" * 16
    vw.files["SLink2/SLink2DB.sbslnk"] = b"XLNK" + b"\x00" * 1000
    vw.files["Actor/GeneralParamList/Player_Link.bgparamlist"] = bytes(v_pio.to_binary())
    _, van_sarc = vw.write()

    mw = oead.SarcWriter(endian=oead.Endianness.Little)
    mw.files["blyt/PaGuideKeySmoke_00.bflyt"] = old_lyt
    mw.files["bgsh/__ArchiveShader.bnsh"] = b"BNSH_150"
    mw.files["timg/__Combined.bntx"] = b"BNTX\x00\x00\x00\x00" + b"\x00" * 0x1C + struct.pack("<I", 919) + b"\x00" * 16
    mw.files["SLink2/SLink2DB.sbslnk"] = b"XLNK" + b"\x00" * 400
    mw.files["Actor/GeneralParamList/Player_Link.bgparamlist"] = bytes(m_pio.to_binary())
    _, mod_sarc = mw.write()

    warns: list[str] = []
    san_b, changed = _sanitize_switch_sarc(bytes(mod_sarc), bytes(van_sarc), warns, "Pack/Bootup.pack")
    assert changed
    out = oead.Sarc(san_b)
    assert bytes(out.get_file("blyt/PaGuideKeySmoke_00.bflyt").data) == van_lyt
    assert bytes(out.get_file("bgsh/__ArchiveShader.bnsh").data) == b"BNSH_190"
    assert struct.unpack_from("<I", bytes(out.get_file("timg/__Combined.bntx").data), 0x24)[0] == 927
    assert bytes(out.get_file("SLink2/SLink2DB.sbslnk").data) == b"XLNK" + b"\x00" * 1000
    out_pio = oead.aamp.ParameterIO.from_binary(bytes(out.get_file("Actor/GeneralParamList/Player_Link.bgparamlist").data))
    assert oead.aamp.Name(0xA4F6CB6C) not in out_pio.lists


def test_upgrade_switch_actor_info_grows_bfres_heavy_shrine_instsize(tmp_path: Path) -> None:
    """High-shape/high-material modded BFRES actors (e.g. DgnMrgPrt_Dungeon059 133 shapes / 11 mats)
    must have their ActorInfo instSize grown so per-actor sead::ExpHeap never OOMs on load."""
    import struct
    import oead
    from zelda_mod_converter.converter import _upgrade_switch_actor_info

    def _make_fres(shapes: int, mats: int) -> bytes:
        buf = bytearray(0x200)
        buf[0:4] = b"FRES"
        struct.pack_into("<Q", buf, 0x28, 0x100)  # fmdl_off
        struct.pack_into("<H", buf, 0xB8, 1)      # fmdl_cnt
        buf[0x100:0x104] = b"FMDL"
        struct.pack_into("<H", buf, 0x16A, shapes)
        struct.pack_into("<H", buf, 0x16C, mats)
        return bytes(oead.yaz0.compress(bytes(buf)))

    def _make_dgn_pack(shapes: int, mats: int) -> bytes:
        w = oead.SarcWriter(endian=oead.Endianness.Little)
        w.files["Model/DgnMrgPrt_Dungeon059.sbfres"] = _make_fres(shapes, mats)
        _, b = w.write()
        return bytes(b)

    van_romfs = tmp_path / "van"
    mod_romfs = tmp_path / "mod"
    (van_romfs / "Actor").mkdir(parents=True)
    (van_romfs / "Pack").mkdir(parents=True)
    (mod_romfs / "Actor").mkdir(parents=True)
    (mod_romfs / "Pack").mkdir(parents=True)

    (van_romfs / "Pack" / "Dungeon059.pack").write_bytes(_make_dgn_pack(48, 48))
    (mod_romfs / "Pack" / "Dungeon059.pack").write_bytes(_make_dgn_pack(133, 11))

    ai_doc = oead.byml.Hash({
        "Actors": oead.byml.Array([
            oead.byml.Hash({"name": "DgnMrgPrt_Dungeon059", "bfres": "DgnMrgPrt_Dungeon059", "instSize": oead.S32(1785208), "profile": "MapConstPassive"})
        ]),
        "Hashes": oead.byml.Array([oead.S32(1)]),
    })
    ai_bytes = bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(ai_doc, False, 2))))
    van_ai = van_romfs / "Actor" / "ActorInfo.product.sbyml"
    mod_ai = mod_romfs / "Actor" / "ActorInfo.product.sbyml"
    van_ai.write_bytes(ai_bytes)
    mod_ai.write_bytes(ai_bytes)

    warns: list[str] = []
    _upgrade_switch_actor_info(
        mod_ai, van_ai, from_wiiu=False, warnings=warns, romfs_dir=mod_romfs, vanilla_romfs_dir=van_romfs
    )
    out_doc = oead.byml.from_binary(bytes(oead.yaz0.decompress(mod_ai.read_bytes())))
    new_inst = int(out_doc["Actors"][0]["instSize"])
    assert new_inst >= 4_000_000


def test_upgrade_switch_actor_info_floors_custom_clones_reusing_vanilla_model(tmp_path: Path) -> None:
    """Custom *C clone actors reusing a vanilla Switch (bfres, mainModel) must get at least the vanilla Switch instSize."""
    import oead
    from zelda_mod_converter.converter import _upgrade_switch_actor_info

    van_doc = oead.byml.Hash({
        "Actors": oead.byml.Array([
            oead.byml.Hash({"name": "DgnObj_DLC_BattleRoom_Parts_B_01", "bfres": "DgnObj_DLC_BattleRoom_Parts_B", "mainModel": "Parts_B_01", "instSize": oead.S32(205136), "profile": "MapDynamicActive"}),
        ]),
        "Hashes": oead.byml.Array([oead.S32(1)]),
    })
    mod_doc = oead.byml.Hash({
        "Actors": oead.byml.Array([
            oead.byml.Hash({"name": "DgnObj_DLC_BattleRoom_Parts_B_01", "bfres": "DgnObj_DLC_BattleRoom_Parts_B", "mainModel": "Parts_B_01", "instSize": oead.S32(205136), "profile": "MapDynamicActive"}),
            oead.byml.Hash({"name": "DgnObj_DLC_BattleRoom_Parts_B_01C", "bfres": "DgnObj_DLC_BattleRoom_Parts_B", "mainModel": "Parts_B_01", "instSize": oead.S32(162432), "profile": "MapDynamicActive"}),
        ]),
        "Hashes": oead.byml.Array([oead.S32(1), oead.S32(2)]),
    })
    van_ai = tmp_path / "van.sbyml"
    mod_ai = tmp_path / "mod.sbyml"
    van_ai.write_bytes(bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(van_doc, False, 2)))))
    mod_ai.write_bytes(bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(mod_doc, False, 2)))))

    warns: list[str] = []
    _upgrade_switch_actor_info(mod_ai, van_ai, from_wiiu=False, warnings=warns)
    out_doc = oead.byml.from_binary(bytes(oead.yaz0.decompress(mod_ai.read_bytes())))
    by_n = {str(a["name"]): int(a["instSize"]) for a in out_doc["Actors"]}
    assert by_n["DgnObj_DLC_BattleRoom_Parts_B_01C"] >= 205136





