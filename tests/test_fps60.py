from pathlib import Path

from zelda_mod_converter import fps60


def test_build_pchtxt_contains_build_id_and_all_sites() -> None:
    text = fps60.build_pchtxt()
    assert f"@nsobid-{fps60.BUILD_ID}" in text
    assert "@flag offset_shift 0x100" in text
    assert "@enabled" in text and "@stop" in text
    assert "00B00228 21008052" in text
    assert "00F3F124 21008052" in text
    assert "0089B7E4 21008052" in text


def test_install_60fps(tmp_path: Path) -> None:
    out = fps60.install_60fps(tmp_path)
    assert out == tmp_path / fps60.MOD_NAME / "exefs" / "1.5.0.pchtxt"
    assert out.is_file()
    assert "@nsobid-16A91992BBA71201E98756F3BC8F5D2F" in out.read_text(encoding="utf-8")
