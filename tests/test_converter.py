"""Tests for Phase 2 deterministic converter."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import oead
import rstb
import zstandard

from zelda_mod_converter.converter import ConversionTarget, convert_mod


def _make_byml(text: str, big_endian: bool) -> bytes:
    return bytes(oead.byml.to_binary(oead.byml.from_text(text), big_endian=big_endian))


def _make_sarc(files: dict[str, bytes], big_endian: bool) -> bytes:
    endian = oead.Endianness.Big if big_endian else oead.Endianness.Little
    writer = oead.SarcWriter(endian=endian)
    for k, v in files.items():
        writer.files[k] = v
    _, raw = writer.write()
    return bytes(raw)


def test_convert_wiiu_to_switch_swaps_endianness_and_paths(tmp_path: Path, monkeypatch) -> None:
    import zelda_mod_converter.converter as conv

    monkeypatch.setattr(conv, "bcml_available", lambda: False)
    src_zip = tmp_path / "wiiu_mod.zip"
    table = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=True)
    table.set_size("Actor/ActorInfo.product.byml", 1234)
    rstb_buf = io.BytesIO()
    table.write(rstb_buf, be=True)

    sarc_bytes = _make_sarc(
        {"Actor/Unit/Link.byml": _make_byml("Hp: 200", big_endian=True)},
        big_endian=True,
    )

    with zipfile.ZipFile(src_zip, "w") as zf:
        zf.writestr("MyMod/content/Actor/Pack/Link.sbactorpack", bytes(oead.yaz0.compress(sarc_bytes)))
        zf.writestr(
            "MyMod/content/System/Resource/ResourceSizeTable.product.srsizetable",
            bytes(oead.yaz0.compress(rstb_buf.getvalue())),
        )
        zf.writestr("MyMod/rules.txt", "[Definition]\nname = Test\n")
        zf.writestr("MyMod/content/Model/Link.bfres", b"FRES0405dummy")

    out_dir = tmp_path / "out"
    res = convert_mod(
        source_path=src_zip,
        target=ConversionTarget.parse("botw_switch_1.9.0"),
        output_dir=out_dir,
    )

    assert res.converted_files == 2
    assert res.copied_files == 1
    assert any("rules.txt" in w for w in res.warnings)
    assert any("binary asset(s)" in w for w in res.warnings)

    out_zip = Path(res.output_zip_path)
    assert out_zip.exists()

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
        assert "romfs/Actor/Pack/Link.sbactorpack" in names
        assert "romfs/System/Resource/ResourceSizeTable.product.srsizetable" in names
        assert "rules.txt" not in names

        sarc_raw = bytes(oead.yaz0.decompress(zf.read("romfs/Actor/Pack/Link.sbactorpack")))
        assert sarc_raw[:4] == b"SARC"
        assert sarc_raw[6:8] == b"\xff\xfe"  # Little-endian Switch BOM

        inner_sarc = oead.Sarc(sarc_raw)
        inner_byml = bytes(inner_sarc.get_file("Actor/Unit/Link.byml").data)
        assert inner_byml[:2] == b"YB"  # Little-endian BYML

        rstb_raw = bytes(
            oead.yaz0.decompress(zf.read("romfs/System/Resource/ResourceSizeTable.product.srsizetable"))
        )
        parsed_rstb = rstb.ResourceSizeTable(rstb_raw, be=False)
        assert parsed_rstb.get_size("Actor/ActorInfo.product.byml") == 1234


def test_convert_with_three_way_merge_preserves_target_fixes(tmp_path: Path) -> None:
    # Create base 1.5.0, target 1.9.0, and mod based on 1.5.0
    dump_150 = tmp_path / "dump_150"
    dump_190 = tmp_path / "dump_190"
    (dump_150 / "Actor").mkdir(parents=True)
    (dump_190 / "Actor").mkdir(parents=True)

    (dump_150 / "Actor" / "Params.byml").write_bytes(
        _make_byml("Hp: 100\nBugfixFlag: false\n", big_endian=False)
    )
    (dump_190 / "Actor" / "Params.byml").write_bytes(
        _make_byml("Hp: 100\nBugfixFlag: true\n", big_endian=False)
    )

    cfg_path = tmp_path / "dumps.toml"
    cfg_path.write_text(
        f'[botw.switch."1.5.0"]\nromfs = "{dump_150.as_posix()}"\n\n'
        f'[botw.switch."1.9.0"]\nromfs = "{dump_190.as_posix()}"\n',
        encoding="utf-8",
    )

    mod_dir = tmp_path / "hp_mod"
    (mod_dir / "romfs" / "Actor").mkdir(parents=True)
    (mod_dir / "romfs" / "Actor" / "Params.byml").write_bytes(
        _make_byml("Hp: 250\nBugfixFlag: false\n", big_endian=False)
    )

    res = convert_mod(
        source_path=mod_dir,
        target=ConversionTarget.parse("botw_switch_1.9.0"),
        output_dir=tmp_path / "out",
        source_override=ConversionTarget.parse("botw_switch_1.5.0"),
        dumps_config_path=cfg_path,
    )

    assert res.merged_3way_files == 1
    assert res.warnings == []

    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        merged = oead.byml.from_binary(zf.read("romfs/Actor/Params.byml"))
        assert int(merged["Hp"]) == 250
        assert bool(merged["BugfixFlag"]) is True


def test_rebuild_botw_rstb_never_shrinks_or_drops_vanilla_entries(tmp_path: Path) -> None:
    from zelda_mod_converter.converter import _rebuild_botw_rstb

    base = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=False)
    base.set_size("Physics/System/RagdollControllerKeyList.brgcon", 9016)
    base.set_size("Sound/Resource/M_SceneStatic.bars", 18905320)
    b_buf = io.BytesIO()
    base.write(b_buf, be=False)
    base_path = tmp_path / "base.srsizetable"
    base_path.write_bytes(bytes(oead.yaz0.compress(b_buf.getvalue())))

    # Broken UKMM RSTB that dropped brgcon and shrank M_SceneStatic.bars
    mod_tbl = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=False)
    mod_tbl.set_size("Sound/Resource/M_SceneStatic.bars", 12701048)
    mod_tbl.set_size("Model/CustomSamus.bfres", 500000)
    m_buf = io.BytesIO()
    mod_tbl.write(m_buf, be=False)

    mod_romfs = tmp_path / "romfs"
    out_rstb = mod_romfs / "System" / "Resource" / "ResourceSizeTable.product.srsizetable"
    out_rstb.parent.mkdir(parents=True)
    out_rstb.write_bytes(bytes(oead.yaz0.compress(m_buf.getvalue())))

    _rebuild_botw_rstb(mod_romfs, base_path, out_rstb, big_endian=False)
    merged = rstb.ResourceSizeTable(bytes(oead.yaz0.decompress(out_rstb.read_bytes())), be=False)
    assert merged.get_size("Physics/System/RagdollControllerKeyList.brgcon") == 9016
    assert merged.get_size("Sound/Resource/M_SceneStatic.bars") == 18905320
    assert merged.get_size("Model/CustomSamus.bfres") == 500000


def test_rebuild_botw_rstb_grows_nested_actorpack_bphysics_to_switch_64bit_envelope(tmp_path: Path) -> None:
    from zelda_mod_converter.converter import _rebuild_botw_rstb

    # Vanilla Switch RSTB with an unchanged 1 MB vanilla effect that must NOT be bloated,
    # and a modified .bas file that shrank slightly on disk yet still needs Switch 64-bit growth.
    base_tbl = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=False)
    base_tbl.set_size("Effect/GameResident.esetlist", 1_000_000)
    base_tbl.set_size("Actor/AS/Player_CutS3.bas", 23608)
    base_tbl.set_size("Actor/GeneralParamList/Player_Link.bgparamlist", 10696)
    b_buf = io.BytesIO()
    base_tbl.write(b_buf, be=False)
    base_path = tmp_path / "base.srsizetable"
    base_path.write_bytes(bytes(oead.yaz0.compress(b_buf.getvalue())))

    # Vanilla romfs containing matching Pack/Bootup.pack + TitleBG.pack/GameROMPlayer
    van_romfs = tmp_path / "van_romfs"
    (van_romfs / "Pack").mkdir(parents=True)
    van_eff = b"VFXB" + b"\x00" * 989_996
    (van_romfs / "Pack" / "Bootup.pack").write_bytes(
        _make_sarc({"Effect/GameResident.sesetlist": van_eff}, big_endian=False)
    )
    van_player = _make_sarc(
        {
            "Actor/AS/Player_CutS3.bas": b"AAMP" + b"\x01" * 3772,
            "Actor/GeneralParamList/Player_Link.bgparamlist": b"AAMP" + b"\x02" * 2060,
        },
        big_endian=False,
    )
    (van_romfs / "Pack" / "TitleBG.pack").write_bytes(
        _make_sarc({"Actor/Pack/GameROMPlayer.sbactorpack": bytes(oead.yaz0.compress(van_player))}, big_endian=False)
    )

    # Mod ships a Wii U 32-bit RSTB with unaligned 13002 (mod 8 == 2!), stale dungeon bloat,
    # Wii U .Tex1 name_map entry, and undersized MagOre.bphysics (11464) — all must be ignored!
    mod_tbl = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=True)
    mod_tbl.set_size("Actor/Physics/MagOre.bphysics", 11464)
    mod_tbl.set_size("Actor/GeneralParamList/Player_Link.bgparamlist", 13002)
    mod_tbl.name_map["Model/Item_Roast_08.Tex1.bfres"] = 28672
    m_buf = io.BytesIO()
    mod_tbl.write(m_buf, be=True)

    mod_romfs = tmp_path / "romfs"
    out_rstb = mod_romfs / "System" / "Resource" / "ResourceSizeTable.product.srsizetable"
    out_rstb.parent.mkdir(parents=True)
    out_rstb.write_bytes(bytes(oead.yaz0.compress(m_buf.getvalue())))

    # Nested depth-2 SARCs inside Pack/TitleBG.pack:
    # - Item_Ore_F.sbactorpack -> brand-new MagOre.bphysics (1884 B)
    # - GameROMPlayer.sbactorpack -> modified Player_CutS3.bas (shrank 3776 -> 3756 B!) + Player_Link.bgparamlist (2068 B)
    inner_actor = _make_sarc({"Actor/Physics/MagOre.bphysics": b"AAMP" + b"\x00" * 1880}, big_endian=False)
    mod_player = _make_sarc(
        {
            "Actor/AS/Player_CutS3.bas": b"AAMP" + b"\x09" * 3752,
            "Actor/GeneralParamList/Player_Link.bgparamlist": b"AAMP" + b"\x03" * 2064,
        },
        big_endian=False,
    )
    titlebg = _make_sarc(
        {
            "Actor/Pack/Item_Ore_F.sbactorpack": bytes(oead.yaz0.compress(inner_actor)),
            "Actor/Pack/GameROMPlayer.sbactorpack": bytes(oead.yaz0.compress(mod_player)),
        },
        big_endian=False,
    )
    (mod_romfs / "Pack").mkdir(parents=True)
    (mod_romfs / "Pack" / "TitleBG.pack").write_bytes(titlebg)
    (mod_romfs / "Pack" / "Bootup.pack").write_bytes(
        _make_sarc({"Effect/GameResident.sesetlist": van_eff}, big_endian=False)
    )

    # Also a top-level Actor/Pack/*.sbactorpack with a brand-new .bchemical not in mod RSTB at all
    new_actor = _make_sarc({"Actor/Chemical/CustomChem.bchemical": b"AAMP" + b"\x00" * 300}, big_endian=False)
    (mod_romfs / "Actor" / "Pack").mkdir(parents=True)
    (mod_romfs / "Actor" / "Pack" / "CustomActor.sbactorpack").write_bytes(bytes(oead.yaz0.compress(new_actor)))

    # Also Bootup_USen.pack containing grown Message/Msg_USen.product.ssarc (must grow in RSTB,
    # while internal .msbt children must NOT be added to RSTB)
    msg_sarc = _make_sarc({"EventFlowMsg/Relics.msbt": b"MsgStdBn" + b"\x00" * 8000}, big_endian=False)
    bootup_usen = _make_sarc(
        {"Message/Msg_USen.product.ssarc": bytes(oead.yaz0.compress(msg_sarc))},
        big_endian=False,
    )
    (mod_romfs / "Pack" / "Bootup_USen.pack").write_bytes(bootup_usen)

    _rebuild_botw_rstb(mod_romfs, base_path, out_rstb, big_endian=False, vanilla_romfs_dir=van_romfs)
    merged = rstb.ResourceSizeTable(bytes(oead.yaz0.decompress(out_rstb.read_bytes())), be=False)
    # 1884 * 9.0 + 1024 = 17980 -> aligned 17984 (> Wii U 11464!)
    assert merged.get_size("Actor/Physics/MagOre.bphysics") >= 17980
    assert merged.get_size("Actor/Chemical/CustomChem.bchemical") >= 304 * 9 + 2048
    assert merged.get_size("Message/Msg_USen.product.sarc") >= len(msg_sarc) + 512
    assert merged.get_size("EventFlowMsg/Relics.msbt") == 0
    # Modified file that shrank on disk (3776 -> 3756) STILL gets full Switch 64-bit envelope (32,352)!
    assert merged.get_size("Actor/AS/Player_CutS3.bas") >= 32352
    # Unaligned Wii U 13002 must NOT leak; Player_Link.bgparamlist gets aligned Switch envelope (14,208)
    pl_sz = merged.get_size("Actor/GeneralParamList/Player_Link.bgparamlist")
    assert pl_sz >= 14208 and pl_sz % 32 == 0
    # All Switch RSTB entries must be 8-byte aligned and no Wii U .Tex1 name_map entries may leak
    assert all(sz % 8 == 0 for sz in merged.crc32_map.values())
    assert all(sz % 8 == 0 for sz in merged.name_map.values())
    assert "Model/Item_Roast_08.Tex1.bfres" not in merged.name_map
    # Unchanged vanilla effect must stay exact at 1,000,000 (0 bytes bloat!)
    assert merged.get_size("Effect/GameResident.esetlist") == 1_000_000

    # Validator must accept the rebuilt Switch RSTB and reject unaligned / Wii U .Tex1 entries
    from zelda_mod_converter.models import Game, Platform
    from zelda_mod_converter.validator import validate_output_tree

    assert validate_output_tree(mod_romfs, Game.BOTW, Platform.SWITCH).passed is True
    bad_tbl = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=False)
    bad_tbl.set_size("Actor/GeneralParamList/Player_Link.bgparamlist", 13002)
    bad_tbl.name_map["Model/Item_Roast_08.Tex1.bfres"] = 28672
    bad_buf = io.BytesIO()
    bad_tbl.write(bad_buf, be=False)
    out_rstb.write_bytes(bytes(oead.yaz0.compress(bad_buf.getvalue())))
    bad_rep = validate_output_tree(mod_romfs, Game.BOTW, Platform.SWITCH)
    assert bad_rep.passed is False
    assert any("Unaligned Switch RSTB" in i for i in bad_rep.issues)
    assert any(".Tex1/.Tex2" in i for i in bad_rep.issues)


def test_raw_wiiu_mod_strips_eftb_and_updates_nested_pack_rstb(tmp_path: Path, monkeypatch) -> None:
    import zelda_mod_converter.converter as conv

    # Ensure test runs deterministically without external Mono/BCML subprocess
    monkeypatch.setattr(conv, "bcml_available", lambda: False)

    # Minimal Switch dump with empty RSTB
    dump = tmp_path / "dump_150"
    (dump / "System" / "Resource").mkdir(parents=True)
    empty_rstb = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=False)
    buf = io.BytesIO()
    empty_rstb.write(buf, be=False)
    (dump / "System" / "Resource" / "ResourceSizeTable.product.srsizetable").write_bytes(
        bytes(oead.yaz0.compress(buf.getvalue()))
    )
    cfg = tmp_path / "dumps.toml"
    cfg.write_text(f'[botw.switch."1.5.0"]\nromfs = "{dump.as_posix()}"\n', encoding="utf-8")

    # Raw Wii U folder with an EFTB effect binary and a Pack containing a BYML
    mod_dir = tmp_path / "raw_wiiu"
    (mod_dir / "content" / "Effect").mkdir(parents=True)
    (mod_dir / "content" / "Pack").mkdir(parents=True)
    (mod_dir / "content" / "Effect" / "Player_GameRom.sesetlist").write_bytes(
        bytes(oead.yaz0.compress(b"EFTB\x00\x00\x00\x14Game"))
    )
    pack_bytes = _make_sarc(
        {"Actor/ResidentActors.byml": _make_byml("Test: 1", big_endian=True)},
        big_endian=True,
    )
    (mod_dir / "content" / "Pack" / "Bootup.pack").write_bytes(pack_bytes)

    res = convert_mod(
        source_path=mod_dir,
        target=ConversionTarget.parse("botw_switch_1.5.0"),
        output_dir=tmp_path / "out",
        source_override=ConversionTarget.parse("botw_wiiu_1.5.0"),
        dumps_config_path=cfg,
    )

    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "romfs/Effect/Player_GameRom.sesetlist" not in names
        assert "romfs/Pack/Bootup.pack" in names
        assert "romfs/System/Resource/ResourceSizeTable.product.srsizetable" in names

        rstb_raw = bytes(
            oead.yaz0.decompress(zf.read("romfs/System/Resource/ResourceSizeTable.product.srsizetable"))
        )
        parsed = rstb.ResourceSizeTable(rstb_raw, be=False)
        assert parsed.get_size("Actor/ResidentActors.byml") > 0


def test_sanitize_switch_sarc_fixes_blal_xlnk_and_nested_layout() -> None:
    import struct
    from zelda_mod_converter.converter import _sanitize_switch_sarc

    # Vanilla Switch nested Common.sblarc with LE FLYT
    v_common = _make_sarc({"blyt/Demo.bflyt": b"FLYT\xff\xfe\x14\x00VANILLA"}, big_endian=False)
    v_bootup = _make_sarc(
        {
            "Sound/LoopAssetList.blal": b"BLAL\xff\xfe\x01\x00" + struct.pack("<II", 1, 0x11223344),
            "ELink2/ELink2DB.sbelnk": bytes(oead.yaz0.compress(b"XLNK\x10\x00\x00\x00\x1e\x00\x00\x00LE")),
            "Layout/Common.sblarc": bytes(oead.yaz0.compress(v_common)),
        },
        big_endian=False,
    )

    # Modded Bootup.pack with Wii U BE BLAL, BE XLNK, and BE FLYT inside Common.sblarc
    m_common = _make_sarc({"blyt/Demo.bflyt": b"FLYT\xfe\xff\x00\x14WIIU_BE"}, big_endian=False)
    m_bootup = _make_sarc(
        {
            "Sound/LoopAssetList.blal": b"BLAL\xfe\xff\x01\x00" + struct.pack(">II", 2, 0xAABBCCDD),
            "ELink2/ELink2DB.sbelnk": bytes(oead.yaz0.compress(b"XLNK\x00\x00\x00\x10\x00\x00\x00\x1eBE")),
            "Layout/Common.sblarc": bytes(oead.yaz0.compress(m_common)),
        },
        big_endian=False,
    )

    warnings: list[str] = []
    fixed_bytes, changed = _sanitize_switch_sarc(m_bootup, v_bootup, warnings, "romfs/Pack/Bootup.pack")
    assert changed is True
    assert len(warnings) == 3

    fs = oead.Sarc(fixed_bytes)
    blal = bytes(fs.get_file("Sound/LoopAssetList.blal").data)
    assert blal[:6] == b"BLAL\xff\xfe"
    assert struct.unpack_from("<II", blal, 8) == (2, 0xAABBCCDD)

    elink = bytes(oead.yaz0.decompress(bytes(fs.get_file("ELink2/ELink2DB.sbelnk").data)))
    assert elink.endswith(b"LE")

    common = oead.Sarc(bytes(oead.yaz0.decompress(bytes(fs.get_file("Layout/Common.sblarc").data))))
    assert bytes(common.get_file("blyt/Demo.bflyt").data).startswith(b"FLYT\xff\xfe")


def test_remap_bcml_switch_bnp_title_id_paths() -> None:
    from zelda_mod_converter.converter import _remap_rel_path
    from zelda_mod_converter.models import Platform

    assert (
        _remap_rel_path("01007EF00011E000/romfs/Model/Link.sbfres", Platform.SWITCH, Platform.SWITCH)
        == "romfs/Model/Link.sbfres"
    )
    assert (
        _remap_rel_path("01007EF00011F001/romfs/Map/A.smubin", Platform.SWITCH, Platform.SWITCH)
        == "dlc/01007EF00011F001/romfs/Map/A.smubin"
    )
    assert (
        _remap_rel_path("aoc/0010/Map/MainField/A-1/A-1_Static.smubin", Platform.WIIU, Platform.SWITCH)
        == "dlc/01007EF00011F001/romfs/Map/MainField/A-1/A-1_Static.smubin"
    )
    assert (
        _remap_rel_path("RelicsMod/aoc/0010/Pack/FinalTrial.pack", Platform.WIIU, Platform.SWITCH)
        == "dlc/01007EF00011F001/romfs/Pack/FinalTrial.pack"
    )
    assert (
        _remap_rel_path("dlc/01007EF00011F001/romfs/Pack/FinalTrial.pack", Platform.SWITCH, Platform.WIIU)
        == "aoc/0010/Pack/FinalTrial.pack"
    )


def test_sanitize_switch_sarc_strips_eftb_gx2_drc_and_restores_vanilla_switch_entries(tmp_path: Path) -> None:
    from zelda_mod_converter.converter import _sanitize_switch_sarc

    v_common = _make_sarc({"blyt/Demo.bflyt": b"FLYT\xff\xfe\x00\x14SW_LE"}, big_endian=False)
    v_pack = _make_sarc(
        {
            "Effect/GameResident.sesetlist": bytes(oead.yaz0.compress(b"VFXB\xff\xfeSW_VFX")),
            "Layout/Common.sblarc": bytes(oead.yaz0.compress(v_common)),
            "Terrain/System/tera_resource.Nin_NX_NVN.release.ssarc": b"NVN_TERRAIN",
            "Model/Link.Tex.sbfres": b"VANILLA_LINK_TEX",
            "Model/Terrain.Tex.sbfres": b"VANILLA_TERRAIN_TEX",
        },
        big_endian=False,
    )

    m_common = _make_sarc(
        {
            "blyt/Demo.bflyt": b"FLYT\xfe\xff\x00\x14WIIU_BE",
            "blyt/PaMessageTipsDrcImage_00.bflyt": b"FLYT\xfe\xff\x00\x14DRC_ONLY",
        },
        big_endian=False,
    )
    m_bootup_only = _make_sarc({"blyt/BootUp_00.bflyt": b"FLYT\xfe\xff\x00\x14BOOT"}, big_endian=False)
    m_pack = _make_sarc(
        {
            "Effect/GameResident.sesetlist": bytes(oead.yaz0.compress(b"EFTB\x00\x00\x00\x14WIIU_EFT")),
            "Effect/CustomOnly.sesetlist": bytes(oead.yaz0.compress(b"EFTB\x00\x00\x00\x14CUSTOM")),
            "System/Layout/font_BuildinShader.gsh": b"Gfx2WIIU_SHADER",
            "Terrain/System/tera_resource.Cafe_Cafe_GX2.release.ssarc": b"GX2_TERRAIN",
            "Layout/BootUp.sblarc": bytes(oead.yaz0.compress(m_bootup_only)),
            "Layout/Common.sblarc": bytes(oead.yaz0.compress(m_common)),
        },
        big_endian=False,
    )

    mod_romfs = tmp_path / "romfs"
    (mod_romfs / "Model").mkdir(parents=True)
    (mod_romfs / "Model" / "Link.Tex.sbfres").write_bytes(b"MODDED_LINK_TEX")

    warnings: list[str] = []
    fixed, changed = _sanitize_switch_sarc(
        m_pack,
        v_pack,
        warnings,
        "romfs/Pack/TitleBG.pack",
        restore_missing_vanilla=True,
        mod_romfs_root=mod_romfs,
    )
    assert changed is True
    fs = oead.Sarc(fixed)
    names = {f.name for f in fs.get_files()}

    # Wii U hardware/EFTB/BootUp entries removed
    assert "System/Layout/font_BuildinShader.gsh" not in names
    assert "Terrain/System/tera_resource.Cafe_Cafe_GX2.release.ssarc" not in names
    assert "Layout/BootUp.sblarc" not in names
    assert "Effect/CustomOnly.sesetlist" not in names

    # Vanilla EFTB replaced with Switch VFXB
    gr = bytes(oead.yaz0.decompress(bytes(fs.get_file("Effect/GameResident.sesetlist").data)))
    assert gr.startswith(b"VFXB")

    # Common.sblarc: Demo replaced with LE, Wii U-only DRC layout dropped
    common = oead.Sarc(bytes(oead.yaz0.decompress(bytes(fs.get_file("Layout/Common.sblarc").data))))
    cnames = {f.name for f in common.get_files()}
    assert "blyt/PaMessageTipsDrcImage_00.bflyt" not in cnames
    assert bytes(common.get_file("blyt/Demo.bflyt").data).startswith(b"FLYT\xff\xfe")

    # Missing Switch-required resources restored (preferring modded loose Link.Tex.sbfres!)
    assert bytes(fs.get_file("Terrain/System/tera_resource.Nin_NX_NVN.release.ssarc").data) == b"NVN_TERRAIN"
    assert bytes(fs.get_file("Model/Terrain.Tex.sbfres").data) == b"VANILLA_TERRAIN_TEX"
    assert bytes(fs.get_file("Model/Link.Tex.sbfres").data) == b"MODDED_LINK_TEX"


def test_install_zip_to_eden_routes_dlc(tmp_path: Path, monkeypatch) -> None:
    import zelda_mod_converter.converter as conv
    from zelda_mod_converter.models import Game

    load_dir = tmp_path / "load" / "01007EF00011E000"
    load_dir.parent.mkdir(parents=True)
    monkeypatch.setattr(conv, "find_eden_load_dir", lambda game: load_dir)

    zip_path = tmp_path / "m.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("romfs/Actor/a.bin", b"1")
        zf.writestr("dlc/01007EF00011F001/romfs/Map/b.bin", b"2")

    dest = conv.install_zip_to_eden(zip_path, Game.BOTW, "mymod")
    assert (dest / "romfs/Actor/a.bin").read_bytes() == b"1"
    assert (tmp_path / "load/01007EF00011F001/mymod/romfs/Map/b.bin").read_bytes() == b"2"


def test_convert_totk_skips_code_patches_and_keeps_zs(tmp_path: Path) -> None:
    mod_zip = tmp_path / "totk_test.zip"
    cctx = zstandard.ZstdCompressor()
    byml_zs = cctx.compress(_make_byml("Stamina: 500", big_endian=False))
    with zipfile.ZipFile(mod_zip, "w") as zf:
        zf.writestr("romfs/RSDB/Player.bgyml.zs", byml_zs)
        zf.writestr("exefs/1.1.1.pchtxt", "@nsobid-1234\n00000000 1F2003D5\n")

    res = convert_mod(
        source_path=mod_zip,
        target=ConversionTarget.parse("totk_switch_1.2.1"),
        output_dir=tmp_path / "out",
    )

    assert res.converted_files + res.copied_files == 1
    assert res.skipped_code_files == 1
    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "romfs/RSDB/Player.bgyml.zs" in names
        assert "exefs/1.1.1.pchtxt" not in names


def test_upgrade_switch_actor_info_and_validator(tmp_path: Path) -> None:
    import zlib
    from zelda_mod_converter.converter import _upgrade_switch_actor_info
    from zelda_mod_converter.models import Game, Platform
    from zelda_mod_converter.validator import validate_output_tree

    def _write_actor_info(path: Path, actors: list[dict[str, object]]) -> None:
        pairs = sorted(((zlib.crc32(str(a["name"]).encode()) & 0xFFFFFFFF), a) for a in actors)
        doc = oead.byml.Hash(
            {
                "Actors": oead.byml.Array(
                    [
                        oead.byml.Hash(
                            {
                                "name": str(a["name"]),
                                "profile": str(a["profile"]),
                                "instSize": oead.S32(int(a["instSize"])),
                            }
                        )
                        for _, a in pairs
                    ]
                ),
                "Hashes": oead.byml.Array([oead.U32(h) for h, _ in pairs]),
            }
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(doc, False, 2)))))

    van_ai = tmp_path / "van" / "Actor" / "ActorInfo.product.sbyml"
    _write_actor_info(
        van_ai,
        [
            {"name": "GameROMPlayer", "profile": "Player", "instSize": 1_593_464},
            {"name": "Weapon_Lsword_031", "profile": "WeaponLargeSword", "instSize": 120_016},
            {"name": "Enemy_Bokoblin_Junior", "profile": "Enemy", "instSize": 741_792},
            {"name": "TwnObj_Village_HatenoRock_A_01_Far", "profile": "MapConstPassive", "instSize": 75_656},
        ],
    )

    mod_root = tmp_path / "mod"
    mod_ai = mod_root / "romfs" / "Actor" / "ActorInfo.product.sbyml"
    _write_actor_info(
        mod_ai,
        [
            {"name": "GameROMPlayer", "profile": "Player", "instSize": 1_099_572},
            {"name": "Weapon_Lsword_031", "profile": "WeaponLargeSword", "instSize": 48_800},
            {"name": "Enemy_Bokoblin_Junior", "profile": "Enemy", "instSize": 464_868},
            {"name": "TwnObj_Village_HatenoRock_A_01_Far", "profile": "MapConstPassive", "instSize": 16_884},
            {"name": "Enemy_Bokoblin_Malice", "profile": "Enemy", "instSize": 469_600},
            {"name": "BloodyDayCheck", "profile": "MapConstActive", "instSize": 340},
        ],
    )

    # Before upgrading, validator must reject Wii U 32-bit instSize values
    bad_rep = validate_output_tree(mod_root, Game.BOTW, Platform.SWITCH)
    assert not bad_rep.passed
    assert any("ActorInfo instSize" in i for i in bad_rep.issues)

    warnings: list[str] = []
    up_van, up_new = _upgrade_switch_actor_info(mod_ai, van_ai, from_wiiu=True, warnings=warnings)
    assert up_van == 4
    assert up_new == 2
    assert any("Upgraded ActorInfo.product.sbyml" in w for w in warnings)

    # Verify upgraded values, U32 hashes preserved, and validator passes
    out_doc = oead.byml.from_binary(bytes(oead.yaz0.decompress(mod_ai.read_bytes())))
    by_name = {str(a["name"]): int(a["instSize"]) for a in out_doc["Actors"]}
    assert by_name["GameROMPlayer"] == 1_593_464
    assert by_name["Weapon_Lsword_031"] == 120_016
    assert by_name["Enemy_Bokoblin_Junior"] == 741_792
    assert by_name["TwnObj_Village_HatenoRock_A_01_Far"] == 75_656
    assert by_name["Enemy_Bokoblin_Malice"] >= 800_000
    assert 1_000 <= by_name["BloodyDayCheck"] <= 4_096
    assert all(isinstance(h, oead.U32) for h in out_doc["Hashes"])

    ok_rep = validate_output_tree(mod_root, Game.BOTW, Platform.SWITCH)
    assert ok_rep.passed, ok_rep.issues


def test_convert_mods_batch_dedup_isolation_and_cancel(tmp_path: Path) -> None:
    from zelda_mod_converter.converter import convert_mods_batch

    # Two valid BotW Wii U zips sharing the same filename stem in different dirs
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    mod_a = dir_a / "cool_mod.zip"
    mod_b = dir_b / "cool_mod.zip"
    for p, val in ((mod_a, 10), (mod_b, 20)):
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("content/Actor/Test.byml", _make_byml(f"Val: {val}", big_endian=True))

    # One invalid cross-game TotK mod to verify failure isolation
    bad_totk = tmp_path / "totk_only.zip"
    cctx = zstandard.ZstdCompressor()
    with zipfile.ZipFile(bad_totk, "w") as zf:
        zf.writestr("romfs/RSDB/Player.bgyml.zs", cctx.compress(_make_byml("Stamina: 500", big_endian=False)))

    progress_events: list[tuple[int, str]] = []
    batch = convert_mods_batch(
        source_paths=[mod_a, bad_totk, mod_b],
        target=ConversionTarget.parse("botw_switch_1.5.0"),
        output_dir=tmp_path / "out",
        progress_cb=lambda pct, msg: progress_events.append((pct, msg)),
    )

    assert batch.total == 3
    assert batch.succeeded == 2
    assert batch.failed == 1
    assert batch.cancelled is False
    assert batch.items[0].ok is True
    assert batch.items[1].ok is False
    assert "Cross-game" in (batch.items[1].error or "")
    assert batch.items[2].ok is True
    out_0 = Path(batch.items[0].result.output_zip_path)  # type: ignore[union-attr]
    out_2 = Path(batch.items[2].result.output_zip_path)  # type: ignore[union-attr]
    assert out_0.exists() and out_2.exists()
    assert out_0.name != out_2.name
    assert progress_events[-1][0] == 100

    # Cancellation after first item
    done_count = 0

    def _stop() -> bool:
        return done_count >= 1

    def _on_done(_idx: int, _total: int, _item) -> None:
        nonlocal done_count
        done_count += 1

    cancelled = convert_mods_batch(
        source_paths=[mod_a, mod_b],
        target=ConversionTarget.parse("botw_switch_1.5.0"),
        output_dir=tmp_path / "out_cancel",
        item_done_cb=_on_done,
        stop_check=_stop,
    )
    assert cancelled.cancelled is True
    assert cancelled.succeeded == 1
    assert len(cancelled.items) == 1


def test_cli_multi_file_convert_and_inspect(tmp_path: Path, capsys) -> None:
    import json
    from zelda_mod_converter.cli import main as cli_main

    mod1 = tmp_path / "m1.zip"
    mod2 = tmp_path / "m2.zip"
    for p, val in ((mod1, 1), (mod2, 2)):
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("content/Actor/A.byml", _make_byml(f"V: {val}", big_endian=True))

    rc_ins = cli_main(["inspect", str(mod1), str(mod2), "--json"])
    assert rc_ins == 0
    ins_data = json.loads(capsys.readouterr().out)
    assert isinstance(ins_data, list) and len(ins_data) == 2

    out_dir = tmp_path / "cli_out"
    rc_conv = cli_main(
        ["convert", str(mod1), str(mod2), "--to", "botw_switch_1.5.0", "--out-dir", str(out_dir), "--json"]
    )
    assert rc_conv == 0
    conv_data = json.loads(capsys.readouterr().out)
    assert conv_data["total"] == 2
    assert conv_data["succeeded"] == 2
    assert conv_data["failed"] == 0
    assert Path(conv_data["items"][0]["result"]["output_zip_path"]).exists()
    assert Path(conv_data["items"][1]["result"]["output_zip_path"]).exists()


def test_bcml2_native_bnp_merge_and_zero_byte_pack_skip(tmp_path: Path) -> None:
    import zlib
    from zelda_mod_converter.bcml2 import is_bcml2_bnp

    # Build minimal Switch vanilla dump (TitleBG.pack, ActorInfo, Armor_210_Head.sbactorpack, RSTB)
    sw_dump = tmp_path / "sw_dump"
    (sw_dump / "Pack").mkdir(parents=True)
    (sw_dump / "Actor" / "Pack").mkdir(parents=True)
    (sw_dump / "System" / "Resource").mkdir(parents=True)

    # Vanilla TitleBG.pack with 2 files
    van_tbg = _make_sarc(
        {"WorldMgr/normal.bwinfo": b"AAMP_OLD", "Keep/Vanilla.bin": b"KEEP_ME"},
        big_endian=False,
    )
    (sw_dump / "Pack" / "TitleBG.pack").write_bytes(van_tbg)

    # Vanilla ActorInfo with Armor_210_Head
    h_armor = zlib.crc32(b"Armor_210_Head") & 0xFFFFFFFF
    van_ai_doc = oead.byml.Hash(
        {
            "Actors": oead.byml.Array(
                [
                    oead.byml.Hash(
                        {
                            "name": "Armor_210_Head",
                            "profile": "ArmorHead",
                            "instSize": oead.S32(208_000),
                            "armorEffectEffectType": "None",
                        }
                    )
                ]
            ),
            "Hashes": oead.byml.Array([oead.U32(h_armor)]),
        }
    )
    (sw_dump / "Actor" / "ActorInfo.product.sbyml").write_bytes(
        bytes(oead.yaz0.compress(bytes(oead.byml.to_binary(van_ai_doc, False, 2))))
    )

    # Vanilla Armor_210_Head.sbactorpack with an AAMP .bgparamlist
    pio = oead.aamp.ParameterIO()
    sub = oead.aamp.ParameterList()
    pobj = oead.aamp.ParameterObject()
    pobj.params[oead.aamp.Name(4109404722)] = oead.aamp.Parameter(oead.FixedSafeString32("None"))
    pobj.params[oead.aamp.Name(284633890)] = oead.aamp.Parameter(oead.S32(0))
    sub.objects[oead.aamp.Name(1373831911)] = pobj
    pio.lists[oead.aamp.Name(2767637356)] = sub
    van_actor = _make_sarc(
        {"Actor/GeneralParamList/Armor_210_Head.bgparamlist": bytes(pio.to_binary())},
        big_endian=False,
    )
    (sw_dump / "Actor" / "Pack" / "Armor_210_Head.sbactorpack").write_bytes(
        bytes(oead.yaz0.compress(van_actor))
    )

    # Vanilla Switch RSTB
    van_rstb = rstb.ResourceSizeTable(b"", be=False)
    van_rstb.set_size("Actor/Pack/Armor_210_Head.bactorpack", 16384)
    buf = io.BytesIO()
    van_rstb.write(buf, be=False)
    (sw_dump / "System" / "Resource" / "ResourceSizeTable.product.srsizetable").write_bytes(
        bytes(oead.yaz0.compress(buf.getvalue()))
    )

    cfg = tmp_path / "dumps.toml"
    cfg.write_text(f'[botw.switch."1.5.0"]\nromfs = "{sw_dump.as_posix()}"\n', encoding="utf-8")

    # Build a legacy BCML 2.x .bnp folder (no info.json, has rules.txt + logs/* + partial TitleBG.pack + 0-byte pack)
    bnp_dir = tmp_path / "legacy_v2_mod"
    (bnp_dir / "content" / "Pack").mkdir(parents=True)
    (bnp_dir / "aoc" / "0010" / "Pack").mkdir(parents=True)
    (bnp_dir / "logs").mkdir(parents=True)
    (bnp_dir / "rules.txt").write_text("[Definition]\nname = Legacy V2\n", encoding="utf-8")
    (bnp_dir / "content" / "Pack" / "TitleBG.pack").write_bytes(
        _make_sarc({"WorldMgr/normal.bwinfo": b"AAMP_WINTER"}, big_endian=True)
    )
    (bnp_dir / "aoc" / "0010" / "Pack" / "AocMainField.pack").write_bytes(b"")  # 0-byte placeholder
    (bnp_dir / "logs" / "packs.log").write_text(
        "name,path\nPack/TitleBG.pack,content\\Pack\\TitleBG.pack\n", encoding="utf-8"
    )
    (bnp_dir / "logs" / "actorinfo.yml").write_text(
        f"{h_armor}: {{armorEffectEffectLevel: 1, armorEffectEffectType: ResistCold}}\n",
        encoding="utf-8",
    )
    (bnp_dir / "logs" / "deepmerge.yml").write_text(
        "content/Actor/Pack/Armor_210_Head.sbactorpack//Actor/GeneralParamList/Armor_210_Head.bgparamlist: !list\n"
        "  objects: {}\n"
        "  lists:\n"
        "    2767637356: !list\n"
        "      objects:\n"
        "        1373831911: !obj {4109404722: !str32 ResistCold, 284633890: 1}\n"
        "      lists: {}\n",
        encoding="utf-8",
    )
    assert is_bcml2_bnp(bnp_dir) is True

    res = convert_mod(
        source_path=bnp_dir,
        target=ConversionTarget.parse("botw_switch_1.5.0"),
        output_dir=tmp_path / "out",
        dumps_config_path=cfg,
    )
    assert res.validation_passed, res.validation_issues

    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "dlc/01007EF00011F001/romfs/Pack/AocMainField.pack" not in names
        assert not any("logs/" in n for n in names)

        # Partial TitleBG.pack merged onto vanilla (keeps Keep/Vanilla.bin + updates WorldMgr/normal.bwinfo)
        tbg_s = oead.Sarc(zf.read("romfs/Pack/TitleBG.pack"))
        assert bytes(tbg_s.get_file("Keep/Vanilla.bin").data) == b"KEEP_ME"
        assert bytes(tbg_s.get_file("WorldMgr/normal.bwinfo").data) == b"AAMP_WINTER"

        # ActorInfo merged preserving Switch 64-bit instSize & U32 Hashes
        ai_out = oead.byml.from_binary(bytes(oead.yaz0.decompress(zf.read("romfs/Actor/ActorInfo.product.sbyml"))))
        assert ai_out["Actors"][0]["armorEffectEffectType"] == "ResistCold"
        assert int(ai_out["Actors"][0]["instSize"]) == 208_000
        assert isinstance(ai_out["Hashes"][0], oead.U32)

        # deepmerge.yml AAMP patched inside Armor_210_Head.sbactorpack
        ap_s = oead.Sarc(bytes(oead.yaz0.decompress(zf.read("romfs/Actor/Pack/Armor_210_Head.sbactorpack"))))
        pio_out = oead.aamp.ParameterIO.from_binary(
            bytes(ap_s.get_file("Actor/GeneralParamList/Armor_210_Head.bgparamlist").data)
        )
        obj_out = pio_out.lists[oead.aamp.Name(2767637356)].objects[oead.aamp.Name(1373831911)]
        assert str(obj_out.params[oead.aamp.Name(4109404722)].v) == "ResistCold"
        assert int(obj_out.params[oead.aamp.Name(284633890)].v) == 1


def test_pack_loose_mainfield_statics_replaces_zero_byte_aoc_pack(tmp_path: Path) -> None:
    from zelda_mod_converter.converter import _pack_loose_mainfield_statics

    van_dlc = tmp_path / "van_dlc"
    (van_dlc / "Pack").mkdir(parents=True)
    van_amf = _make_sarc(
        {
            "Map/MainField/E-6/E-6_Static.smubin": b"VANILLA_E6",
            "Map/MainField/E-6/E-6_TeraTree.sblwp": b"VANILLA_TREES",
        },
        big_endian=False,
    )
    (van_dlc / "Pack" / "AocMainField.pack").write_bytes(van_amf)

    mod_dlc = tmp_path / "mod_dlc"
    (mod_dlc / "Map" / "MainField" / "E-6").mkdir(parents=True)
    (mod_dlc / "Map" / "MainField" / "E-6" / "E-6_Static.smubin").write_bytes(b"REBUILT_CASTLE_TOWN")

    warnings: list[str] = []
    packed = _pack_loose_mainfield_statics(
        mod_dlc,
        "Pack/AocMainField.pack",
        van_dlc / "Pack" / "AocMainField.pack",
        warnings,
        "DLC MainField",
    )
    assert packed == 1
    assert any("Packed 1 loose DLC MainField" in w for w in warnings)
    out_sarc = oead.Sarc((mod_dlc / "Pack" / "AocMainField.pack").read_bytes())
    assert bytes(out_sarc.get_file("Map/MainField/E-6/E-6_Static.smubin").data) == b"REBUILT_CASTLE_TOWN"
    assert bytes(out_sarc.get_file("Map/MainField/E-6/E-6_TeraTree.sblwp").data) == b"VANILLA_TREES"


def test_prepare_wiiu_bnp_layers_strips_dummy_byml_and_splits_modular_options(tmp_path: Path) -> None:
    import json
    from zelda_mod_converter.bfres_bridge import prepare_wiiu_bnp_layers

    bnp = tmp_path / "modular.bnp"
    info = {
        "name": "Hyrule Rebalance v8",
        "version": "8.0",
        "platform": "wiiu",
        "options": {
            "multi": [
                {"name": "MAIN", "folder": "1MAIN", "default": True},
                {"name": "Beedle", "folder": "2Beedle", "default": True},
                {"name": "OptionalOff", "folder": "3Off", "default": False},
            ],
            "single": [],
        },
    }
    with zipfile.ZipFile(bnp, "w") as zf:
        zf.writestr("info.json", json.dumps(info))
        zf.writestr("content/Actor/dummy.byml", b"")  # 0-byte dummy that crashes bcml.dev.convert_mod
        zf.writestr("logs/rstb.json", '{"Actor/dummy.byml": 260}')
        zf.writestr("options/1MAIN/content/Actor/Test.byml", _make_byml("A: 1", big_endian=True))
        zf.writestr("options/2Beedle/logs/shop.aamp", b"AAMP_SHOP")
        zf.writestr("options/3Off/logs/extra.aamp", b"AAMP_OFF")

    layers, opt_names = prepare_wiiu_bnp_layers(bnp, tmp_path / "work")
    assert opt_names == ["MAIN", "Beedle"]
    # Base had only 0-byte dummy.byml + rstb.json -> skipped cleanly, leaving the 2 default options
    assert [lbl for lbl, _ in layers] == ["MAIN", "Beedle"]
    with zipfile.ZipFile(layers[0][1], "r") as z0:
        assert "content/Actor/Test.byml" in z0.namelist()
        assert "content/Actor/dummy.byml" not in z0.namelist()
        meta0 = json.loads(z0.read("info.json"))
        assert meta0["name"] == "Hyrule Rebalance v8 - MAIN"
        assert meta0["options"] == {}
    with zipfile.ZipFile(layers[1][1], "r") as z1:
        assert "logs/shop.aamp" in z1.namelist()


def test_prepare_wiiu_bnp_layers_falls_back_to_first_multi_option_when_all_optional(tmp_path: Path) -> None:
    import json
    from zelda_mod_converter.bfres_bridge import prepare_wiiu_bnp_layers

    bnp = tmp_path / "all_optional.bnp"
    info = {
        "name": "Pure Optional Mod",
        "version": "1.0",
        "platform": "wiiu",
        "options": {
            "multi": [
                {"name": "Preset A", "folder": "PresetA", "default": False},
                {"name": "Preset B", "folder": "PresetB", "default": False},
            ],
            "single": [],
        },
    }
    with zipfile.ZipFile(bnp, "w") as zf:
        zf.writestr("info.json", json.dumps(info))
        zf.writestr("options/PresetA/logs/deepmerge.aamp", b"AAMP_A")
        zf.writestr("options/PresetB/logs/deepmerge.aamp", b"AAMP_B")

    layers, opt_names = prepare_wiiu_bnp_layers(bnp, tmp_path / "work_opt")
    assert opt_names == ["Preset A"]
    assert [lbl for lbl, _ in layers] == ["Preset A"]


def test_rebuild_botw_rstb_grows_actorinfo_above_stale_mod_entry(tmp_path: Path) -> None:
    import io
    import zlib
    import rstb
    from zelda_mod_converter.converter import _rebuild_botw_rstb

    # Vanilla Switch RSTB (does not contain Actor/ActorInfo.product.byml)
    van_table = rstb.ResourceSizeTable(b"", be=False)
    van_buf = io.BytesIO()
    van_table.write(van_buf, be=False)
    van_rstb = tmp_path / "van.srsizetable"
    van_rstb.write_bytes(bytes(oead.yaz0.compress(van_buf.getvalue())))

    mod_root = tmp_path / "mod" / "romfs"
    (mod_root / "Actor").mkdir(parents=True)
    (mod_root / "System" / "Resource").mkdir(parents=True)

    # Merged ActorInfo.product.sbyml that grew larger than a stale mod RSTB entry
    big_ai = _make_byml("Actors:\n" + "\n".join(f"  - name: CustomActor_{i:04d}" for i in range(400)), big_endian=False)
    (mod_root / "Actor" / "ActorInfo.product.sbyml").write_bytes(bytes(oead.yaz0.compress(big_ai)))

    stale_table = rstb.ResourceSizeTable(b"", be=False)
    stale_table.set_size("Actor/ActorInfo.product.byml", len(big_ai) - 1024)
    stale_buf = io.BytesIO()
    stale_table.write(stale_buf, be=False)
    out_rstb = mod_root / "System" / "Resource" / "ResourceSizeTable.product.srsizetable"
    out_rstb.write_bytes(bytes(oead.yaz0.compress(stale_buf.getvalue())))

    _rebuild_botw_rstb(mod_root, van_rstb, out_rstb, big_endian=False, merge_existing_rstb=True)
    final_table = rstb.ResourceSizeTable(bytes(oead.yaz0.decompress(out_rstb.read_bytes())), be=False)
    crc = zlib.crc32(b"Actor/ActorInfo.product.byml") & 0xFFFFFFFF
    assert final_table.crc32_map[crc] > len(big_ai)


def test_estimate_switch_rstb_size_scales_large_bfres_and_covers_byml_bfevfl() -> None:
    from zelda_mod_converter.converter import _estimate_switch_rstb_size

    # Large non-texture geometry BFRES (e.g. 45 MB) must not be capped at +2 MiB
    large_dec = 45_000_000
    est_large = _estimate_switch_rstb_size("Model/DgnObj_CryptBase_A.bfres", large_dec)
    assert est_large >= int(large_dec * 1.65)
    assert est_large % 32 == 0

    # Small geometry BFRES (e.g. 42 KB arrow) must cover Switch 64-bit runtime overhead (>107 KB)
    est_small = _estimate_switch_rstb_size("Model/Weapon_Arrow_001.bfres", 42_176)
    assert est_small >= 107_088

    # Texture BFRES stays compact (+64 KiB, no 1.65x bloat)
    est_tex = _estimate_switch_rstb_size("Model/Terrain.Tex.bfres", 80_000_000)
    assert 80_065_536 <= est_tex <= 80_100_000

    # Modified BYML and BFEVFL have explicit Switch headroom envelopes
    assert _estimate_switch_rstb_size("Actor/ActorInfo.product.byml", 2_456_156) >= 2_456_156 + 1024
    assert _estimate_switch_rstb_size("EventFlow/Demo017_0.bfevfl", 41_536) >= 41_536 + 1024


def _make_minimal_switch_fres(
    total_len: int,
    models: list[tuple[int, int]],
    anims: int = 0,
) -> bytes:
    """Build a minimal Switch FRES v0.5.0.3 binary with given ``[(shapes, materials), ...]``."""
    import struct as _struct

    hdr_end = 0x100 + len(models) * 0x78
    buf = bytearray(max(total_len, hdr_end))
    buf[0:8] = b"FRES    "
    _struct.pack_into("<Q", buf, 0x28, 0x100)
    _struct.pack_into("<H", buf, 0xBC, len(models))
    _struct.pack_into("<H", buf, 0xBE, anims)
    for i, (shps, mats) in enumerate(models):
        mo = 0x100 + i * 0x78
        buf[mo : mo + 4] = b"FMDL"
        _struct.pack_into("<HHH", buf, mo + 0x68, shps, shps, mats)
    return bytes(buf)


def test_structural_switch_bfres_rstb_prevents_high_shape_oom_and_reclaims_bloat(tmp_path: Path) -> None:
    from zelda_mod_converter.converter import _estimate_switch_rstb_size, _rebuild_botw_rstb
    from zelda_mod_converter.models import Game, Platform
    from zelda_mod_converter.validator import validate_output_tree

    # 1. High-shape/high-material model (like FldObj_HyliaStoneRuin_A-00: 666 KB, 4 models, 41 shapes, 25 mats)
    #    Linear 1.65x only gave ~1.30 MB (crashing ModelResource::initialize_); structural gives ~1.72 MB.
    high_shape = _make_minimal_switch_fres(666_648, [(3, 3), (6, 6), (16, 8), (16, 8)])
    est_high = _estimate_switch_rstb_size("Model/FldObj_HyliaStoneRuin_A-00.bfres", len(high_shape), high_shape)
    assert est_high >= 1_700_000 and est_high % 32 == 0

    # 2. High-poly low-shape model (40 MB geometry, 1 model, 2 shapes, 2 mats) must NOT bloat to 66 MB
    big_mesh = _make_minimal_switch_fres(40_000_000, [(2, 2)])
    est_big = _estimate_switch_rstb_size("Model/BigMesh.bfres", len(big_mesh), big_mesh)
    assert 40_200_000 <= est_big <= 40_600_000

    # 3. Animation-only Switch BFRES (0 models, 69 anims) scales with anim count
    anim_only = _make_minimal_switch_fres(100_000, [], anims=69)
    est_anim = _estimate_switch_rstb_size("Model/FaceAnim.bfres", len(anim_only), anim_only)
    assert est_anim >= 100_000 + 0x4000 + 69 * 1024

    # 4. _rebuild_botw_rstb grows undersized high-shape model AND reclaims stale bloated 71 MB entry on disk
    base_tbl = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=False)
    base_tbl.set_size("Model/FldObj_HyliaStoneRuin_A-00.bfres", 776_320)
    b_buf = io.BytesIO()
    base_tbl.write(b_buf, be=False)
    base_path = tmp_path / "base.srsizetable"
    base_path.write_bytes(bytes(oead.yaz0.compress(b_buf.getvalue())))

    mod_tbl = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=False)
    mod_tbl.set_size("Model/FldObj_HyliaStoneRuin_A-00.bfres", 1_305_568)  # old undersized linear estimate
    mod_tbl.set_size("Model/BigMesh.bfres", 71_000_000)  # old bloated 1.65x/UKMM estimate
    m_buf = io.BytesIO()
    mod_tbl.write(m_buf, be=False)

    mod_romfs = tmp_path / "mod_romfs"
    (mod_romfs / "Model").mkdir(parents=True)
    (mod_romfs / "Model" / "FldObj_HyliaStoneRuin_A-00.sbfres").write_bytes(bytes(oead.yaz0.compress(high_shape)))
    (mod_romfs / "Model" / "BigMesh.sbfres").write_bytes(bytes(oead.yaz0.compress(big_mesh)))
    out_rstb = mod_romfs / "System" / "Resource" / "ResourceSizeTable.product.srsizetable"
    out_rstb.parent.mkdir(parents=True)
    out_rstb.write_bytes(bytes(oead.yaz0.compress(m_buf.getvalue())))

    # Validator catches the undersized high-shape entry BEFORE rebuild
    pre_rep = validate_output_tree(mod_romfs, Game.BOTW, Platform.SWITCH)
    assert pre_rep.passed is False
    assert any("Undersized Switch BFRES RSTB" in iss for iss in pre_rep.issues)

    # Rebuild fixes BOTH the undersized high-shape model and the 71 MB stale bloat
    _rebuild_botw_rstb(mod_romfs, base_path, out_rstb, big_endian=False)
    rebuilt = rstb.ResourceSizeTable(bytes(oead.yaz0.decompress(out_rstb.read_bytes())), be=False)
    assert rebuilt.get_size("Model/FldObj_HyliaStoneRuin_A-00.bfres") == est_high
    assert rebuilt.get_size("Model/BigMesh.bfres") == est_big
    assert validate_output_tree(mod_romfs, Game.BOTW, Platform.SWITCH).passed is True


def _make_bas_bytes(children_map: dict[int, list[int]], total_nodes: int) -> bytes:
    pio = oead.aamp.ParameterIO()
    elems = oead.aamp.ParameterList()
    for i in range(total_nodes):
        el = oead.aamp.ParameterList()
        params = oead.aamp.ParameterObject()
        params.params["TypeIndex"] = oead.aamp.Parameter(oead.S32(97 if i in children_map else 67))
        el.objects["Parameters"] = params
        if i in children_map:
            ch = oead.aamp.ParameterObject()
            for ci, dst in enumerate(children_map[i]):
                ch.params[f"Child{ci}"] = oead.aamp.Parameter(oead.S32(dst))
            el.objects["Children"] = ch
        elems.lists[f"Element{i}"] = el
    pio.lists["Elements"] = elems
    return bytes(pio.to_binary())


def test_repair_bas_bytes_fixes_self_loop_and_back_edge_cycles_and_validator_catches_them(tmp_path: Path) -> None:
    from zelda_mod_converter.converter import _bas_find_graph_issues, _repair_bas_bytes
    from zelda_mod_converter.models import Game, Platform
    from zelda_mod_converter.validator import validate_output_tree

    # Case 1: off-by-one self-loop (node 1 -> [1, 3] with unreferenced leaf node 2)
    cyclic_self = _make_bas_bytes({0: [1], 1: [1, 3]}, total_nodes=4)
    assert _bas_find_graph_issues(oead.aamp.ParameterIO.from_binary(cyclic_self))

    repaired, changed, msg = _repair_bas_bytes(cyclic_self)
    assert changed is True and msg
    rep_pio = oead.aamp.ParameterIO.from_binary(repaired)
    assert not _bas_find_graph_issues(rep_pio)
    ch1 = rep_pio.lists["Elements"].lists["Element1"].objects["Children"]
    assert int(ch1.params["Child0"].v) == 2
    assert int(ch1.params["Child1"].v) == 3

    # Case 2: back-edge cycle (0 -> 1 -> 2 -> 0, with leaf node 3)
    cyclic_back = _make_bas_bytes({0: [1, 3], 1: [2], 2: [0, 3]}, total_nodes=4)
    rep2, changed2, _ = _repair_bas_bytes(cyclic_back)
    assert changed2 is True
    assert not _bas_find_graph_issues(oead.aamp.ParameterIO.from_binary(rep2))

    # Validator must catch cyclic .bas inside an .sbactorpack
    mod_dir = tmp_path / "bad_bas_mod"
    pack_dir = mod_dir / "romfs" / "Actor" / "Pack"
    pack_dir.mkdir(parents=True)
    actor_pack = _make_sarc({"Actor/AS/Player_Slide.bas": cyclic_self}, big_endian=False)
    (pack_dir / "GameROMPlayer.sbactorpack").write_bytes(bytes(oead.yaz0.compress(actor_pack)))
    report = validate_output_tree(mod_dir, Game.BOTW, Platform.SWITCH)
    assert report.passed is False
    assert any("cyclic .bas" in iss for iss in report.issues)




