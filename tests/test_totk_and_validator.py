"""Comprehensive tests for TotK ZsDic/RESTBL, validator, nested archives, and SARC 3-way merges."""

from __future__ import annotations

import zipfile
from pathlib import Path

import oead
import zstandard

from zelda_mod_converter.cli import main as cli_main
from zelda_mod_converter.converter import ConversionTarget, convert_mod, install_zip_to_eden
from zelda_mod_converter.inspector import inspect_mod
from zelda_mod_converter.models import Game, Platform
from zelda_mod_converter.totk import RestblTable, TotkZstdContext
from zelda_mod_converter.validator import validate_output_tree


def _make_byml(text: str, big_endian: bool) -> bytes:
    return bytes(oead.byml.to_binary(oead.byml.from_text(text), big_endian=big_endian))


def _make_sarc(files: dict[str, bytes], big_endian: bool) -> bytes:
    endian = oead.Endianness.Big if big_endian else oead.Endianness.Little
    writer = oead.SarcWriter(endian=endian)
    for k, v in files.items():
        writer.files[k] = v
    _, raw = writer.write()
    return bytes(raw)


def _make_fake_zsdic_pack(dump_romfs: Path) -> bytes:
    """Train a tiny real Zstd dictionary and write Pack/ZsDic.pack.zs."""
    samples = [
        _make_byml(f"ActorName: Weapon_Sword_{i:03d}\nAttackPower: {10 + i}\nDurability: 40\n", False)
        for i in range(40)
    ]
    dict_bytes = zstandard.train_dictionary(4096, samples).as_bytes()
    sarc = _make_sarc(
        {
            "zs.zsdic": dict_bytes,
            "pack.zsdic": dict_bytes,
            "bcett.byml.zsdic": dict_bytes,
        },
        big_endian=False,
    )
    out = dump_romfs / "Pack" / "ZsDic.pack.zs"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(zstandard.ZstdCompressor().compress(sarc))
    return dict_bytes


def test_restbl_roundtrip_and_merge_floor() -> None:
    base = RestblTable()
    base.set_size("Actor/Pack/Player.pack", 100_000)
    base.set_size("RSDB/Weapon.bgyml", 8_192)
    base.name_map["Collision/SpecialName.byml"] = 40_000

    raw = base.to_bytes()
    reparsed = RestblTable(raw)
    assert reparsed.get_size("Actor/Pack/Player.pack") == 100_000
    assert reparsed.get_size("RSDB/Weapon.bgyml") == 8_192
    assert reparsed.get_size("Collision/SpecialName.byml") == 40_000
    assert reparsed.to_bytes() == raw

    # Smaller mod entries must never shrink vanilla floor; larger entries must grow
    mod = RestblTable()
    mod.set_size("Actor/Pack/Player.pack", 50_000)
    mod.set_size("RSDB/Weapon.bgyml", 16_384)
    mod.set_size("RSDB/NewModFile.bgyml", 32_768)
    mod.name_map["Collision/SpecialName.byml"] = 12_000

    reparsed.merge_floor(mod)
    assert reparsed.get_size("Actor/Pack/Player.pack") == 100_000
    assert reparsed.get_size("RSDB/Weapon.bgyml") == 16_384
    assert reparsed.get_size("RSDB/NewModFile.bgyml") == 32_768
    assert reparsed.get_size("Collision/SpecialName.byml") == 40_000


def test_totk_dict_zstd_3way_merge_and_restbl_rebuild(tmp_path: Path) -> None:
    dump_100 = tmp_path / "totk_100"
    dump_121 = tmp_path / "totk_121"
    dict_bytes = _make_fake_zsdic_pack(dump_100)
    _make_fake_zsdic_pack(dump_121)

    zdict = zstandard.ZstdCompressionDict(dict_bytes)
    cctx_dict = zstandard.ZstdCompressor(dict_data=zdict)
    cctx_plain = zstandard.ZstdCompressor()

    # Base 1.0.0 and Target 1.2.1 dumps with dict-compressed BGYML and PACK
    (dump_100 / "RSDB").mkdir(parents=True)
    (dump_121 / "RSDB").mkdir(parents=True)
    (dump_100 / "RSDB" / "Weapon.bgyml.zs").write_bytes(
        cctx_dict.compress(_make_byml("AttackPower: 10\nPatch121Fix: false\n", False))
    )
    (dump_121 / "RSDB" / "Weapon.bgyml.zs").write_bytes(
        cctx_dict.compress(_make_byml("AttackPower: 10\nPatch121Fix: true\n", False))
    )

    (dump_100 / "Pack" / "Actor.pack.zs").write_bytes(
        cctx_dict.compress(
            _make_sarc({"Params/Hero.bgyml": _make_byml("Speed: 1\nFixFlag: false\n", False)}, False)
        )
    )
    (dump_121 / "Pack" / "Actor.pack.zs").write_bytes(
        cctx_dict.compress(
            _make_sarc({"Params/Hero.bgyml": _make_byml("Speed: 1\nFixFlag: true\n", False)}, False)
        )
    )

    # Vanilla 1.2.1 RESTBL
    base_restbl = RestblTable()
    base_restbl.set_size("RSDB/Weapon.bgyml", 500)
    base_restbl.set_size("Keep/VanillaOnly.byml", 99_999)
    res_dir = dump_121 / "System" / "Resource"
    res_dir.mkdir(parents=True)
    (res_dir / "ResourceSizeTable.Product.121.rsizetable.zs").write_bytes(
        cctx_plain.compress(base_restbl.to_bytes())
    )

    cfg = tmp_path / "dumps.toml"
    cfg.write_text(
        f'[totk.switch."1.0.0"]\nromfs = "{dump_100.as_posix()}"\n\n'
        f'[totk.switch."1.2.1"]\nromfs = "{dump_121.as_posix()}"\n',
        encoding="utf-8",
    )

    # Mod built against 1.0.0 using dict-compressed .zs files and an old 100 RESTBL
    old_mod_restbl = RestblTable()
    old_mod_restbl.set_size("Custom/OldEntry.byml", 64_000)

    mod_zip = tmp_path / "totk_power_mod.zip"
    with zipfile.ZipFile(mod_zip, "w") as zf:
        zf.writestr(
            "romfs/RSDB/Weapon.bgyml.zs",
            cctx_dict.compress(_make_byml("AttackPower: 99\nPatch121Fix: false\n", False)),
        )
        zf.writestr(
            "romfs/Pack/Actor.pack.zs",
            cctx_dict.compress(
                _make_sarc({"Params/Hero.bgyml": _make_byml("Speed: 5\nFixFlag: false\n", False)}, False)
            ),
        )
        zf.writestr(
            "romfs/System/Resource/ResourceSizeTable.Product.100.rsizetable.zs",
            cctx_plain.compress(old_mod_restbl.to_bytes()),
        )

    res = convert_mod(
        source_path=mod_zip,
        target=ConversionTarget.parse("totk_switch_1.2.1"),
        output_dir=tmp_path / "out",
        source_override=ConversionTarget.parse("totk_switch_1.0.0"),
        dumps_config_path=cfg,
    )

    assert res.validation_passed is True
    assert res.validation_issues == []
    assert res.merged_3way_files == 2

    zctx = TotkZstdContext(dump_121)
    assert zctx.has_dicts()

    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "romfs/System/Resource/ResourceSizeTable.Product.100.rsizetable.zs" not in names
        assert "romfs/System/Resource/ResourceSizeTable.Product.121.rsizetable.zs" in names

        w_raw, _ = zctx.decompress(zf.read("romfs/RSDB/Weapon.bgyml.zs"), "RSDB/Weapon.bgyml.zs")
        weapon = oead.byml.from_binary(w_raw)
        assert int(weapon["AttackPower"]) == 99
        assert bool(weapon["Patch121Fix"]) is True

        p_raw, _ = zctx.decompress(zf.read("romfs/Pack/Actor.pack.zs"), "Pack/Actor.pack.zs")
        hero = oead.byml.from_binary(bytes(oead.Sarc(p_raw).get_file("Params/Hero.bgyml").data))
        assert int(hero["Speed"]) == 5
        assert bool(hero["FixFlag"]) is True

        rt_raw, _ = zctx.decompress(
            zf.read("romfs/System/Resource/ResourceSizeTable.Product.121.rsizetable.zs"),
            "ResourceSizeTable.Product.121.rsizetable.zs",
        )
        rt = RestblTable(rt_raw)
        assert rt.get_size("Keep/VanillaOnly.byml") == 99_999
        assert rt.get_size("Custom/OldEntry.byml") == 64_000
        assert rt.get_size("RSDB/Weapon.bgyml") > 500
        assert rt.get_size("Pack/Actor.pack") > 0


def test_botw_sarc_inner_byml_3way_merge(tmp_path: Path) -> None:
    dump_150 = tmp_path / "b150"
    dump_190 = tmp_path / "b190"
    (dump_150 / "Actor" / "Pack").mkdir(parents=True)
    (dump_190 / "Actor" / "Pack").mkdir(parents=True)

    (dump_150 / "Actor" / "Pack" / "Link.sbactorpack").write_bytes(
        bytes(oead.yaz0.compress(_make_sarc({"Unit/Stats.byml": _make_byml("Hp: 10\nFix: false\n", False)}, False)))
    )
    (dump_190 / "Actor" / "Pack" / "Link.sbactorpack").write_bytes(
        bytes(oead.yaz0.compress(_make_sarc({"Unit/Stats.byml": _make_byml("Hp: 10\nFix: true\n", False)}, False)))
    )
    cfg = tmp_path / "dumps.toml"
    cfg.write_text(
        f'[botw.switch."1.5.0"]\nromfs = "{dump_150.as_posix()}"\n\n'
        f'[botw.switch."1.9.0"]\nromfs = "{dump_190.as_posix()}"\n',
        encoding="utf-8",
    )

    mod_dir = tmp_path / "link_mod"
    (mod_dir / "romfs" / "Actor" / "Pack").mkdir(parents=True)
    (mod_dir / "romfs" / "Actor" / "Pack" / "Link.sbactorpack").write_bytes(
        bytes(oead.yaz0.compress(_make_sarc({"Unit/Stats.byml": _make_byml("Hp: 50\nFix: false\n", False)}, False)))
    )

    res = convert_mod(
        source_path=mod_dir,
        target=ConversionTarget.parse("botw_switch_1.9.0"),
        output_dir=tmp_path / "out",
        source_override=ConversionTarget.parse("botw_switch_1.5.0"),
        dumps_config_path=cfg,
    )
    assert res.merged_3way_files == 1
    assert res.validation_passed is True
    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        sarc = oead.Sarc(bytes(oead.yaz0.decompress(zf.read("romfs/Actor/Pack/Link.sbactorpack"))))
        stats = oead.byml.from_binary(bytes(sarc.get_file("Unit/Stats.byml").data))
        assert int(stats["Hp"]) == 50
        assert bool(stats["Fix"]) is True


def test_unwrap_nested_gamebanana_archive_in_inspect_and_convert(tmp_path: Path, monkeypatch) -> None:
    import zelda_mod_converter.converter as conv

    monkeypatch.setattr(conv, "bcml_available", lambda: False)

    inner_zip = tmp_path / "inner_mod.zip"
    with zipfile.ZipFile(inner_zip, "w") as zf:
        zf.writestr("content/Actor/Stats.byml", _make_byml("Stamina: 300", big_endian=True))

    outer_zip = tmp_path / "gamebanana_download.zip"
    with zipfile.ZipFile(outer_zip, "w") as zf:
        zf.writestr("README.txt", "Install instructions")
        zf.write(inner_zip, "inner_mod.zip")

    inspected = inspect_mod(outer_zip)
    assert inspected.detected_platform == Platform.WIIU
    assert inspected.total_files == 1

    res = convert_mod(
        source_path=outer_zip,
        target=ConversionTarget.parse("botw_switch_1.5.0"),
        output_dir=tmp_path / "out",
    )
    assert res.converted_files == 1
    assert res.validation_passed is True
    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        byml = oead.byml.from_binary(zf.read("romfs/Actor/Stats.byml"))
        assert int(byml["Stamina"]) == 300


def test_validator_catches_leaked_wiiu_and_corrupt_binaries(tmp_path: Path) -> None:
    bad = tmp_path / "bad_switch_mod" / "romfs"
    (bad / "Actor").mkdir(parents=True)
    (bad / "Actor" / "be.byml").write_bytes(_make_byml("X: 1", big_endian=True))
    (bad / "Actor" / "be.sbfres").write_bytes(b"FRES0405dummy")
    (bad / "Actor" / "fx.sesetlist").write_bytes(b"EFTB\x00\x00\x00\x14")
    (bad / "Actor" / "loop.blal").write_bytes(b"BLAL\xfe\xff\x01\x00")
    (bad / "Actor" / "ui.bflyt").write_bytes(b"FLYT\xfe\xff\x00\x14")
    (bad / "Actor" / "snd.bars").write_bytes(b"BARS\x00\x00\x00\x20\xff\xfeFSTP\xfe\xff")
    (bad / "Actor" / "nav.hkcl").write_bytes(b"W\xe0\xe0W\x10\xc0\xc0\x10\x00\x00\x00\x00\x00\x00\x00\x00\x04\x01\x00\x01")
    (bad / "Actor" / "tex.bflim").write_bytes(b"dummy")

    report = validate_output_tree(bad.parent, Game.BOTW, Platform.SWITCH)
    assert report.passed is False
    assert report.checked_files == 8
    assert len(report.issues) == 8

    # CLI validate exit code 2 on bad, 0 on clean
    assert cli_main(["validate", str(bad.parent), "--to", "botw_switch_1.5.0"]) == 2

    good = tmp_path / "good_switch_mod" / "romfs"
    (good / "Actor").mkdir(parents=True)
    (good / "Actor" / "ok.byml").write_bytes(_make_byml("X: 1", big_endian=False))
    assert cli_main(["validate", str(good.parent), "--to", "botw_switch_1.5.0", "--json"]) == 0


def test_install_zip_to_eden_archives_stale_botw_dlc_overlays(tmp_path: Path, monkeypatch) -> None:
    import zelda_mod_converter.converter as conv

    load_dir = tmp_path / "load" / "01007EF00011E000"
    stale_dlc = tmp_path / "load" / "01007EF00011F001" / "old_other_mod" / "romfs"
    load_dir.mkdir(parents=True)
    stale_dlc.mkdir(parents=True)
    (stale_dlc / "Static.smubin").write_bytes(b"stale")
    monkeypatch.setattr(conv, "find_eden_load_dir", lambda game: load_dir)

    z = tmp_path / "new_mod.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("romfs/Actor/ActorInfo.product.sbyml", _make_byml("A: 1", big_endian=False))

    install_zip_to_eden(z, Game.BOTW, "new_mod")
    assert not (tmp_path / "load" / "01007EF00011F001" / "old_other_mod").exists()
    assert (tmp_path / "load" / "01007EF00011F001_disabled" / "old_other_mod" / "romfs" / "Static.smubin").exists()

    # Small non-DLC patch mod must NOT archive an active mod's DLC folder
    active_dlc = tmp_path / "load" / "01007EF00011F001" / "twilight_island" / "romfs"
    active_dlc.mkdir(parents=True)
    (active_dlc / "E-2_Dynamic.smubin").write_bytes(b"npc")
    patch = tmp_path / "small_patch.zip"
    with zipfile.ZipFile(patch, "w") as zf:
        zf.writestr("romfs/Model/Mask.sbfres", b"FRES    ")
    install_zip_to_eden(patch, Game.BOTW, "small_patch")
    assert (active_dlc / "E-2_Dynamic.smubin").exists()


def test_progress_eta_tracker_and_formatting() -> None:
    from zelda_mod_converter.progress import ProgressEtaTracker, format_duration

    assert format_duration(45) == "45s"
    assert format_duration(135) == "2m 15s"
    assert format_duration(3900) == "1h 05m"

    tracker = ProgressEtaTracker()
    tracker.reset(now=100.0)
    # Indeterminate phase produces no ETA
    assert tracker.update(-1, now=110.0) is None
    assert tracker.current_eta(now=115.0) is None
    assert tracker.elapsed(now=115.0) == 15.0

    # Determinate starts at 20% at t=120, advances to 40% at t=130 -> 2%/s -> 60% left = 30s
    assert tracker.update(20, now=120.0) is None
    eta = tracker.update(40, now=130.0)
    assert eta is not None and abs(eta - 30.0) < 0.5
    # 5 seconds later without a callback, live countdown ticks down to ~25s
    live = tracker.current_eta(now=135.0)
    assert live is not None and abs(live - 25.0) < 0.5
    assert tracker.update(100, now=160.0) == 0.0


def test_rstb_auto_endian_prevents_double_swap_and_validator_catches_huge_sizes(tmp_path: Path) -> None:
    import io
    import rstb
    from zelda_mod_converter.converter import _convert_rstb_bytes

    tbl = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=False)
    tbl.set_size("Actor/ActorInfo.product.byml", 65536)
    buf = io.BytesIO()
    tbl.write(buf, be=False)
    le_raw = buf.getvalue()

    # Passing src_big_endian=True on an already-LE RSTB must NOT corrupt/swap it
    preserved = _convert_rstb_bytes(le_raw, src_big_endian=True, dst_big_endian=False)
    reparsed = rstb.ResourceSizeTable(preserved, be=False)
    assert reparsed.get_size("Actor/ActorInfo.product.byml") == 65536

    # Validator must catch corrupted >256 MB sizes in RSTB
    bad_tbl = rstb.ResourceSizeTable(b"RSTB\x00\x00\x00\x00\x00\x00\x00\x00", be=False)
    bad_tbl.crc32_map[0x12345678] = 0xFFFD0200
    bad_buf = io.BytesIO()
    bad_tbl.write(bad_buf, be=False)
    bad_dir = tmp_path / "bad_rstb" / "romfs" / "System" / "Resource"
    bad_dir.mkdir(parents=True)
    (bad_dir / "ResourceSizeTable.product.srsizetable").write_bytes(bytes(oead.yaz0.compress(bad_buf.getvalue())))
    rep = validate_output_tree(tmp_path / "bad_rstb", Game.BOTW, Platform.SWITCH)
    assert rep.passed is False
    assert any("Corrupt/byte-swapped RSTB" in i for i in rep.issues)


def test_three_way_merge_preserves_oead_u32_and_f32_types() -> None:
    from zelda_mod_converter.converter import _convert_byml_bytes

    def _doc(hp: int, fix: bool) -> bytes:
        h = oead.byml.Hash()
        h["Hashes"] = oead.byml.Array([oead.U32(4294966565), oead.S32(31119)])
        h["Scale"] = oead.F32(1.0)
        h["Hp"] = oead.S32(hp)
        h["Fix"] = fix
        return bytes(oead.byml.to_binary(h, big_endian=False))

    merged_raw, did_3way, conflicts = _convert_byml_bytes(
        _doc(hp=250, fix=False),
        dst_big_endian=False,
        base_raw=_doc(hp=100, fix=False),
        target_raw=_doc(hp=100, fix=True),
    )
    assert did_3way is True and conflicts == []
    merged = oead.byml.from_binary(merged_raw)
    assert isinstance(merged["Hashes"][0], oead.U32)
    assert int(merged["Hashes"][0]) == 4294966565
    assert isinstance(merged["Scale"], oead.F32)
    assert int(merged["Hp"]) == 250
    assert bool(merged["Fix"]) is True


def test_botw_language_pack_mirroring_and_ukmm_default_options(tmp_path: Path) -> None:
    from zelda_mod_converter.bfres_bridge import (
        _extract_default_ukmm_options,
        _mirror_ukmm_lang_entries,
    )
    from zelda_mod_converter.converter import _mirror_botw_language_packs

    # 1. UKMM EUen -> USen mirroring
    files, manifest = _mirror_ukmm_lang_entries(
        {"Message/Msg_EUen.product.sarc": b"dummy_msg"},
        "content:\n- Pack/Bootup_EUen.pack\naoc: []\n",
    )
    assert files["Message/Msg_USen.product.sarc"] == b"dummy_msg"
    assert "- Pack/Bootup_USen.pack" in manifest

    # 2. Default options extraction (handles !Specific custom YAML tag)
    meta = (
        "platform: !Specific Wii U\n"
        "option_groups:\n"
        "- name: Recommended\n"
        "  defaults: [Shrine Overhaul]\n"
        "  options:\n"
        "  - name: Shrine Overhaul\n"
        "    path: Shrine Overhaul\n"
        "  - name: Optional Extra\n"
        "    path: Optional Extra\n"
    )
    assert _extract_default_ukmm_options(meta) == [("Shrine Overhaul", "Shrine Overhaul")]

    # 3. Raw/BCML Pack/Bootup_EUen.pack -> Pack/Bootup_USen.pack SARC mirroring
    pack_dir = tmp_path / "Pack"
    pack_dir.mkdir()
    eu_sarc = _make_sarc({"Message/Msg_EUen.product.ssarc": b"MSGDATA"}, big_endian=False)
    (pack_dir / "Bootup_EUen.pack").write_bytes(eu_sarc)
    warns: list[str] = []
    assert _mirror_botw_language_packs(pack_dir, warns) == 1
    us_sarc = oead.Sarc((pack_dir / "Bootup_USen.pack").read_bytes())
    assert bytes(us_sarc.get_file("Message/Msg_USen.product.ssarc").data) == b"MSGDATA"




