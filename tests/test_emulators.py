"""Tests for multi-emulator detection and installation across Switch and Wii U emulators."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from zelda_mod_converter.cli import main as cli_main
from zelda_mod_converter.emulators import (
    EMULATORS,
    find_emulator_mod_dir,
    install_zip_to_emulator,
)
from zelda_mod_converter.models import Game, Platform


def _make_switch_mod_zip(path: Path, with_dlc: bool = False) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("romfs/Actor/test.byml", b"YBtest")
        if with_dlc:
            zf.writestr("dlc/01007EF00011F001/romfs/Map/Static.smubin", b"dlc")
    return path


def _make_wiiu_mod_zip(path: Path, include_rules: bool = False) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("content/Actor/test.byml", b"BYtest")
        if include_rules:
            zf.writestr("rules.txt", "[Definition]\nname = CustomRules\n")
    return path


def test_all_popular_emulators_registered() -> None:
    ids = {e.id for e in EMULATORS}
    assert {
        "eden",
        "ryujinx",
        "kenji-nx",
        "citron",
        "sudachi",
        "yuzu",
        "suyu",
        "torzu",
        "eglantine",
        "lichii",
        "dozer",
        "nexo2",
        "cemu",
        "atmosphere",
    }.issubset(ids)


@pytest.mark.parametrize(
    "emu_id",
    ["eden", "citron", "sudachi", "yuzu", "suyu", "torzu", "eglantine", "lichii", "dozer", "nexo2"],
)
def test_yuzu_family_install_and_dlc_archiving(tmp_path: Path, emu_id: str) -> None:
    emu_base = tmp_path / emu_id
    stale = emu_base / "load" / "01007EF00011F001" / "stale_mod" / "romfs"
    stale.mkdir(parents=True)
    (stale / "old.bin").write_bytes(b"old")

    z = _make_switch_mod_zip(tmp_path / "botw_mod.zip", with_dlc=True)
    spec, dest = install_zip_to_emulator(
        z, Game.BOTW, Platform.SWITCH, emulator_id=emu_id, mod_name="fresh_mod", custom_base_dir=emu_base
    )
    assert spec.id == emu_id
    assert dest == emu_base / "load" / "01007EF00011E000" / "fresh_mod"
    assert (dest / "romfs" / "Actor" / "test.byml").read_bytes() == b"YBtest"
    assert (emu_base / "load" / "01007EF00011F001" / "fresh_mod" / "romfs" / "Map" / "Static.smubin").exists()
    assert not (emu_base / "load" / "01007EF00011F001" / "stale_mod").exists()
    assert (emu_base / "load" / "01007EF00011F001_disabled" / "stale_mod" / "romfs" / "old.bin").exists()


@pytest.mark.parametrize("emu_id", ["ryujinx", "kenji-nx"])
def test_ryujinx_and_kenji_lowercase_title_ids(tmp_path: Path, emu_id: str) -> None:
    emu_base = tmp_path / emu_id
    emu_base.mkdir()

    botw_zip = _make_switch_mod_zip(tmp_path / "botw.zip", with_dlc=True)
    spec, dest = install_zip_to_emulator(
        botw_zip, Game.BOTW, Platform.SWITCH, emulator_id=emu_id, mod_name="link_mod", custom_base_dir=emu_base
    )
    assert spec.id == emu_id
    assert dest == emu_base / "mods" / "contents" / "01007ef00011e000" / "link_mod"
    assert (dest / "romfs" / "Actor" / "test.byml").exists()
    assert (emu_base / "mods" / "contents" / "01007ef00011f001" / "link_mod" / "romfs" / "Map" / "Static.smubin").exists()

    totk_zip = _make_switch_mod_zip(tmp_path / "totk.zip")
    _, totk_dest = install_zip_to_emulator(
        totk_zip, Game.TOTK, Platform.SWITCH, emulator_id=emu_id, mod_name="totk_mod", custom_base_dir=emu_base
    )
    assert totk_dest == emu_base / "mods" / "contents" / "0100f2c0115b6000" / "totk_mod"


def test_cemu_install_generates_and_preserves_rules_txt(tmp_path: Path) -> None:
    cemu_base = tmp_path / "Cemu"
    cemu_base.mkdir()

    z_no_rules = _make_wiiu_mod_zip(tmp_path / "wiiu_no_rules.zip", include_rules=False)
    spec, dest = install_zip_to_emulator(
        z_no_rules, Game.BOTW, Platform.WIIU, emulator_id="cemu", mod_name="MyWiiUMod", custom_base_dir=cemu_base
    )
    assert spec.id == "cemu"
    assert dest == cemu_base / "graphicPacks" / "MyWiiUMod"
    assert (dest / "content" / "Actor" / "test.byml").read_bytes() == b"BYtest"
    rules_text = (dest / "rules.txt").read_text(encoding="utf-8")
    assert "00050000101C9400" in rules_text
    assert "name = MyWiiUMod" in rules_text

    z_with_rules = _make_wiiu_mod_zip(tmp_path / "wiiu_with_rules.zip", include_rules=True)
    _, dest2 = install_zip_to_emulator(
        z_with_rules, Game.BOTW, Platform.WIIU, emulator_id="cemu", mod_name="CustomMod", custom_base_dir=cemu_base
    )
    assert "CustomRules" in (dest2 / "rules.txt").read_text(encoding="utf-8")


def test_atmosphere_sd_install(tmp_path: Path) -> None:
    sd_root = tmp_path / "sd"
    (sd_root / "atmosphere").mkdir(parents=True)
    z = _make_switch_mod_zip(tmp_path / "atm.zip", with_dlc=True)
    spec, dest = install_zip_to_emulator(
        z, Game.BOTW, Platform.SWITCH, emulator_id="atmosphere", custom_base_dir=sd_root
    )
    assert spec.id == "atmosphere"
    assert dest == sd_root / "atmosphere" / "contents" / "01007EF00011E000"
    assert (dest / "romfs" / "Actor" / "test.byml").exists()
    assert (sd_root / "atmosphere" / "contents" / "01007EF00011F001" / "romfs" / "Map" / "Static.smubin").exists()


def test_platform_mismatch_and_env_override(tmp_path: Path, monkeypatch) -> None:
    z_sw = _make_switch_mod_zip(tmp_path / "sw.zip")
    z_wu = _make_wiiu_mod_zip(tmp_path / "wu.zip")

    with pytest.raises(ValueError, match="wiiu emulator"):
        install_zip_to_emulator(z_sw, Game.BOTW, Platform.SWITCH, emulator_id="cemu", custom_base_dir=tmp_path)
    with pytest.raises(ValueError, match="switch emulator"):
        install_zip_to_emulator(z_wu, Game.BOTW, Platform.WIIU, emulator_id="ryujinx", custom_base_dir=tmp_path)

    custom_citron = tmp_path / "portable_citron"
    custom_citron.mkdir()
    monkeypatch.setenv("ZMC_CITRON_DIR", str(custom_citron))
    assert find_emulator_mod_dir("citron", Game.TOTK) == custom_citron / "load" / "0100F2C0115B6000"
    assert cli_main(["emulators", "--json"]) == 0


def test_base_only_standalone_mod_archives_stale_botw_dlc(tmp_path: Path) -> None:
    emu_base = tmp_path / "eden"
    stale = emu_base / "load" / "01007EF00011F001" / "old_overhaul" / "romfs"
    stale.mkdir(parents=True)
    (stale / "old.bin").write_bytes(b"old")

    # Base-only standalone mod with RSTB/Dungeon pack (no own DLC) should archive stale DLC
    z_standalone = tmp_path / "base_standalone.zip"
    with zipfile.ZipFile(z_standalone, "w") as zf:
        zf.writestr("romfs/Pack/Dungeon030.pack", b"SARC")
        zf.writestr("romfs/System/Resource/ResourceSizeTable.product.srsizetable", b"RSTB")
    install_zip_to_emulator(
        z_standalone, Game.BOTW, Platform.SWITCH, emulator_id="eden", mod_name="earth_temple", custom_base_dir=emu_base
    )
    assert not (emu_base / "load" / "01007EF00011F001" / "old_overhaul").exists()
    assert (emu_base / "load" / "01007EF00011F001_disabled" / "old_overhaul" / "romfs" / "old.bin").exists()

    # Tiny texture-only patch without RSTB/Bootup/Dungeon/ActorInfo/Map should NOT wipe active DLC
    active_dlc = emu_base / "load" / "01007EF00011F001" / "active_overhaul" / "romfs"
    active_dlc.mkdir(parents=True)
    (active_dlc / "keep.bin").write_bytes(b"keep")
    z_patch = tmp_path / "tiny_patch.zip"
    with zipfile.ZipFile(z_patch, "w") as zf:
        zf.writestr("romfs/Model/Link.Tex.sbfres", b"FRES")
    install_zip_to_emulator(
        z_patch, Game.BOTW, Platform.SWITCH, emulator_id="eden", mod_name="tiny_patch", custom_base_dir=emu_base
    )
    assert (emu_base / "load" / "01007EF00011F001" / "active_overhaul" / "romfs" / "keep.bin").exists()


def test_install_zip_handles_file_vs_directory_collision(tmp_path: Path) -> None:
    emu_base = tmp_path / "eden"
    z = tmp_path / "collision.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("romfs/Terrain/A/MainField", b"")
        zf.writestr("romfs/Terrain/A/MainField/tile.bin", b"DATA")
    _, dest = install_zip_to_emulator(
        z, Game.BOTW, Platform.SWITCH, emulator_id="eden", mod_name="col_mod", custom_base_dir=emu_base
    )
    assert (dest / "romfs" / "Terrain" / "A" / "MainField" / "tile.bin").read_bytes() == b"DATA"


