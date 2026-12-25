"""Tests for Phase 1 mod unpacking, classification, and CLI."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import oead
import pytest
import zstandard

from zelda_mod_converter.cli import main
from zelda_mod_converter.config import load_dumps_config
from zelda_mod_converter.inspector import inspect_mod
from zelda_mod_converter.models import Endianness, FileCategory, Game, Platform


def _make_sarc_yaz0(big_endian: bool) -> bytes:
    endian = oead.Endianness.Big if big_endian else oead.Endianness.Little
    writer = oead.SarcWriter(endian=endian)
    writer.files["Actor/ActorInfo.product.byml"] = bytes(
        oead.byml.to_binary(oead.byml.from_text("Hp: 100"), big_endian=big_endian)
    )
    _, raw_sarc = writer.write()
    return bytes(oead.yaz0.compress(raw_sarc))


def test_botw_switch_directory(tmp_path: Path) -> None:
    mod_dir = tmp_path / "botw_sw_mod"
    pack = mod_dir / "romfs" / "Actor" / "Pack" / "Enemy_Bokoblin.sbactorpack"
    pack.parent.mkdir(parents=True)
    pack.write_bytes(_make_sarc_yaz0(big_endian=False))

    tex = mod_dir / "romfs" / "Model" / "Enemy_Bokoblin.bntx"
    tex.parent.mkdir(parents=True)
    tex.write_bytes(b"BNTX\x00\x00\x00\x00")

    report = inspect_mod(mod_dir)
    assert report.detected_game == Game.BOTW
    assert report.detected_platform == Platform.SWITCH
    assert report.has_code_patches is False
    assert report.is_data_convertible is True
    assert report.total_files == 2

    by_path = {f.rel_path: f for f in report.files}
    sb = by_path["romfs/Actor/Pack/Enemy_Bokoblin.sbactorpack"]
    assert sb.category == FileCategory.CONTAINER
    assert sb.compressed == "yaz0"
    assert sb.endianness == Endianness.LITTLE


def test_botw_wiiu_zip(tmp_path: Path) -> None:
    zip_path = tmp_path / "wiiu_mod.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "MyMod/content/Actor/Pack/Link.sbactorpack",
            _make_sarc_yaz0(big_endian=True),
        )
        zf.writestr(
            "MyMod/content/Actor/ActorInfo.product.sbyml",
            bytes(oead.yaz0.compress(oead.byml.to_binary(oead.byml.from_text("Link: 1"), big_endian=True))),
        )
        zf.writestr("MyMod/rules.txt", "[Definition]\nname = Test\n")

    report = inspect_mod(zip_path)
    assert report.package_kind == "zip"
    assert report.detected_game == Game.BOTW
    assert report.detected_platform == Platform.WIIU
    assert report.has_code_patches is False
    assert report.counts_by_category["container"] == 1
    assert report.counts_by_category["structured_data"] == 1
    assert report.counts_by_category["metadata"] == 1


def test_ukmm_wiiu_botw_zip_not_misdetected_as_totk(tmp_path: Path) -> None:
    zip_path = tmp_path / "ukmm_wiiu.zip"
    cctx = zstandard.ZstdCompressor()
    zstd_blob = cctx.compress(b"fake uk-content payload")

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("meta.yml", "api: 0.17.3\nname: Sample\nplatform: !Specific Wii U\n")
        zf.writestr("manifest.yml", "content:\n- Model/Armor.sbfres\n")
        zf.writestr("Model/Armor.bfres", zstd_blob)
        zf.writestr("UI/StockItem/Armor.bitemico", zstd_blob)

    report = inspect_mod(zip_path)
    assert report.detected_game == Game.BOTW
    assert report.detected_platform == Platform.WIIU


def test_totk_mixed_romfs_and_code_patch(tmp_path: Path) -> None:
    zip_path = tmp_path / "totk_mod.zip"
    cctx = zstandard.ZstdCompressor()
    compressed_byml = cctx.compress(
        bytes(oead.byml.to_binary(oead.byml.from_text("Speed: 2.0"), big_endian=False))
    )

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("romfs/RSDB/GameParameterTable.Product.121.rstbl.byml.zs", compressed_byml)
        zf.writestr("exefs/1.2.1.pchtxt", "@nsobid-deadbeef\n00001234 1F2003D5\n")

    report = inspect_mod(zip_path)
    assert report.detected_game == Game.TOTK
    assert report.detected_platform == Platform.SWITCH
    assert report.has_code_patches is True
    assert report.is_data_convertible is True
    assert len(report.warnings) == 1
    assert "exefs/1.2.1.pchtxt" in report.warnings[0]


def test_zip_slip_rejected(tmp_path: Path) -> None:
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../../outside.txt", b"nope")

    with pytest.raises(ValueError, match="Unsafe archive entry path"):
        inspect_mod(evil_zip)


def test_cli_inspect_json_and_init_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "dumps.toml"
    assert main(["init-config", str(cfg_path)]) == 0
    cfg = load_dumps_config(cfg_path)
    assert "botw" in cfg and "totk" in cfg

    mod_dir = tmp_path / "sample_mod"
    (mod_dir / "romfs").mkdir(parents=True)
    (mod_dir / "romfs" / "test.byml").write_bytes(
        bytes(oead.byml.to_binary({"Test": True}, big_endian=False))
    )
    capsys.readouterr()

    assert main(["inspect", str(mod_dir), "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["detected_game"] == "unknown"
    assert payload["detected_platform"] == "switch"
    assert payload["total_files"] == 1


def test_bcml_log_only_switch_and_wiiu_bnp_classification(tmp_path: Path) -> None:
    sw_bnp = tmp_path / "log_only_switch.bnp"
    with zipfile.ZipFile(sw_bnp, "w") as zf:
        zf.writestr("info.json", json.dumps({"name": "LogOnly", "platform": "switch", "version": "1.0.0"}))
        zf.writestr("logs/actorinfo.yml", "Armor_200: {}\n")
        zf.writestr("logs/rstb.json", "{}")

    sw_rep = inspect_mod(sw_bnp)
    assert sw_rep.detected_game == Game.BOTW
    assert sw_rep.detected_platform == Platform.SWITCH

    wiiu_bnp = tmp_path / "log_only_wiiu.bnp"
    with zipfile.ZipFile(wiiu_bnp, "w") as zf:
        zf.writestr("info.json", json.dumps({"name": "LogOnlyWiiU", "platform": "wiiu", "version": "1.0.0"}))
        zf.writestr("logs/actorinfo.yml", "Armor_200: {}\n")

    wiiu_rep = inspect_mod(wiiu_bnp)
    assert wiiu_rep.detected_game == Game.BOTW
    assert wiiu_rep.detected_platform == Platform.WIIU

