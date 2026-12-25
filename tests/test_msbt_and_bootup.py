"""Tests for MSBT, Ecosystem (.sbeco), nested .sblarc shader/layout, and GameData leading-slash fixes."""

from __future__ import annotations

import struct

import oead

from zelda_mod_converter.converter import _sanitize_switch_sarc
from zelda_mod_converter.models import Game, Platform
from zelda_mod_converter.msbt import (
    convert_animal_unit_speed_bytes,
    convert_beco_bytes,
    convert_msbt_bytes,
    detect_animal_unit_speed_be,
)
from zelda_mod_converter.validator import validate_output_tree


def _make_sarc(files: dict[str, bytes]) -> bytes:
    w = oead.SarcWriter(endian=oead.Endianness.Little)
    for k, v in files.items():
        w.files[k] = v
    _, out = w.write()
    return bytes(out)


def _build_synthetic_msbt(big_endian: bool) -> bytes:
    bom = ">" if big_endian else "<"
    # LBL1: 1 bucket, 1 label "Test" -> idx 0
    lbl_body = struct.pack(bom + "III", 1, 1, 12) + b"\x04Test" + struct.pack(bom + "I", 0)
    lbl_pad = lbl_body + b"\xab" * ((16 - len(lbl_body) % 16) % 16)
    lbl_sec = b"LBL1" + struct.pack(bom + "I", len(lbl_body)) + b"\x00" * 8 + lbl_pad

    # ATR1: 1 entry, size 4, pointing at UTF-16 "Npc\0"
    atr_str = "Npc\x00".encode("utf-16-be" if big_endian else "utf-16-le")
    atr_body = struct.pack(bom + "III", 1, 4, 12) + atr_str
    atr_pad = atr_body + b"\xab" * ((16 - len(atr_body) % 16) % 16)
    atr_sec = b"ATR1" + struct.pack(bom + "I", len(atr_body)) + b"\x00" * 8 + atr_pad

    # TXT2: 1 string: "Hi" + tag(1,0 delay=20) + tag(1,7 icon=0x07,0xcd) + tag(0,3 color=2) + "\0"
    enc = "utf-16-be" if big_endian else "utf-16-le"
    s0 = (
        "Hi".encode(enc)
        + struct.pack(bom + "HHHHI", 0x000E, 1, 0, 4, 20)
        + struct.pack(bom + "HHHH", 0x000E, 1, 7, 2)
        + b"\x07\xcd"
        + struct.pack(bom + "HHHHH", 0x000E, 0, 3, 2, 2)
        + b"\x00\x00"
    )
    txt_body = struct.pack(bom + "II", 1, 8) + s0
    txt_pad = txt_body + b"\xab" * ((16 - len(txt_body) % 16) % 16)
    txt_sec = b"TXT2" + struct.pack(bom + "I", len(txt_body)) + b"\x00" * 8 + txt_pad

    total_sz = 32 + len(lbl_sec) + len(atr_sec) + len(txt_sec)
    hdr = (
        b"MsgStdBn"
        + (b"\xfe\xff" if big_endian else b"\xff\xfe")
        + b"\x00\x00"
        + bytes([1, 3])
        + struct.pack(bom + "H", 3)
        + b"\x00\x00"
        + struct.pack(bom + "I", total_sz)
        + b"\x00" * 10
    )
    return hdr + lbl_sec + atr_sec + txt_sec


def test_msbt_be_to_le_exact_roundtrip() -> None:
    be_msbt = _build_synthetic_msbt(big_endian=True)
    le_expected = _build_synthetic_msbt(big_endian=False)

    converted_le = convert_msbt_bytes(be_msbt, dst_big_endian=False)
    assert converted_le == le_expected
    assert convert_msbt_bytes(converted_le, dst_big_endian=True) == be_msbt


def test_beco_be_to_le_exact_roundtrip() -> None:
    be_beco = struct.pack(">IIIIII", 0x00112233, 2, 10, 0, 0, 4) + struct.pack(">HHHH", 1, 2, 3, 4)
    le_expected = struct.pack("<IIIIII", 0x00112233, 2, 10, 0, 0, 4) + struct.pack("<HHHH", 1, 2, 3, 4)
    converted = convert_beco_bytes(be_beco, dst_big_endian=False)
    assert converted == le_expected
    assert convert_beco_bytes(converted, dst_big_endian=True) == be_beco


def test_animal_unit_speed_be_to_le_exact_roundtrip() -> None:
    # pair_count=2 -> 1 + 2*(1 + 4) = 11 u32/f32 words
    be_aus = struct.pack(">IIffffIffff", 2, 0x00312C1A, 1.5, 2.0, 3.0, 4.0, 0x09876031, 5.0, 6.0, 7.0, 8.0)
    le_expected = struct.pack("<IIffffIffff", 2, 0x00312C1A, 1.5, 2.0, 3.0, 4.0, 0x09876031, 5.0, 6.0, 7.0, 8.0)
    assert detect_animal_unit_speed_be(be_aus) is True
    assert detect_animal_unit_speed_be(le_expected) is False
    converted = convert_animal_unit_speed_bytes(be_aus, dst_big_endian=False)
    assert converted == le_expected
    assert convert_animal_unit_speed_bytes(converted, dst_big_endian=True) == be_aus


def test_sanitize_bootup_common_sblarc_bgsh_gamedata_beco_and_audio_configs(tmp_path) -> None:
    v_common = _make_sarc(
        {
            "bgsh/__ArchiveShader.bnsh": b"BNSH_SW",
            "bgsh/__ArchiveShader.bushvt": b"BUSHVT_SW",
            "blyt/ChangeControllerNN_00.bflyt": b"FLYT\xff\xfeNN",
        }
    )
    v_byml = bytes(oead.byml.to_binary(oead.byml.from_text("Flag: false"), big_endian=False))
    m_byml_mod = bytes(oead.byml.to_binary(oead.byml.from_text("Flag: true"), big_endian=False))
    m_byml_new = bytes(oead.byml.to_binary(oead.byml.from_text("NewFlag: 1"), big_endian=False))
    v_gamedata = _make_sarc({"/bool_data_0.bgdata": v_byml})
    v_att = _make_sarc({"Attenuation/Cmn.baroc": b"AROC\xff\xfe\x02\x00"})
    v_bootup = _make_sarc(
        {
            "Layout/Common.sblarc": bytes(oead.yaz0.compress(v_common)),
            "GameData/gamedata.ssarc": bytes(oead.yaz0.compress(v_gamedata)),
            "Sound/Attenuation/Attenuation.baatarc": v_att,
            "Sound/Group/GroupSetting.bagst": b"AGST\xff\xfe\x02\x00",
            "Ecosystem/LoadBalancer.sbeco": bytes(
                oead.yaz0.compress(struct.pack("<IIIII", 0x00112233, 1, 10, 0, 0) + struct.pack("<HH", 1, 2))
            ),
        }
    )

    m_common = _make_sarc({"bgsh/lyt_ArchiveShader-1_1.bgsh": b"Gfx2WIIU"})
    m_gamedata = _make_sarc({"bool_data_0.bgdata": m_byml_mod, "bool_data_9.bgdata": m_byml_new})
    m_att = _make_sarc({"Attenuation/Cmn.baroc": b"AROC\xfe\xff\x00\x02"})
    m_bootup = _make_sarc(
        {
            "Layout/Common.sblarc": bytes(oead.yaz0.compress(m_common)),
            "GameData/gamedata.ssarc": bytes(oead.yaz0.compress(m_gamedata)),
            "Sound/Attenuation/Attenuation.baatarc": m_att,
            "Sound/Group/GroupSetting.bagst": b"AGST\xfe\xff\x00\x02",
            "Ecosystem/LoadBalancer.sbeco": bytes(
                oead.yaz0.compress(struct.pack(">IIIII", 0x00112233, 1, 10, 0, 0) + struct.pack(">HH", 1, 2))
            ),
        }
    )

    warnings: list[str] = []
    fixed, changed = _sanitize_switch_sarc(
        m_bootup,
        v_bootup,
        warnings,
        "romfs/Pack/Bootup.pack",
        restore_missing_vanilla=True,
    )
    assert changed is True

    # Write into a temp romfs and ensure validator passes 100%!
    out_p = tmp_path / "romfs" / "Pack" / "Bootup.pack"
    out_p.parent.mkdir(parents=True)
    out_p.write_bytes(fixed)
    report = validate_output_tree(tmp_path, Game.BOTW, Platform.SWITCH)
    assert report.passed, report.issues

    fs = oead.Sarc(fixed)
    common = oead.Sarc(bytes(oead.yaz0.decompress(bytes(fs.get_file("Layout/Common.sblarc").data))))
    cnames = {f.name for f in common.get_files()}
    assert "bgsh/lyt_ArchiveShader-1_1.bgsh" not in cnames
    assert "bgsh/__ArchiveShader.bnsh" in cnames
    assert "bgsh/__ArchiveShader.bushvt" in cnames
    assert "blyt/ChangeControllerNN_00.bflyt" in cnames

    gd = oead.Sarc(bytes(oead.yaz0.decompress(bytes(fs.get_file("GameData/gamedata.ssarc").data))))
    gnames = {f.name for f in gd.get_files()}
    assert gnames == {"/bool_data_0.bgdata", "/bool_data_9.bgdata"}
    assert bytes(gd.get_file("/bool_data_0.bgdata").data) == m_byml_mod
