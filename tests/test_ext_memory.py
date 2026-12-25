import pytest

from zelda_mod_converter import ext_memory as em


def test_encoding_matches_vanilla_instructions():
    assert em.movz_w_lsl16(0, 0xC3000000) == bytes.fromhex("0060b852")
    assert em.movz_w_lsl16(8, 0xC1000000) == bytes.fromhex("0820b852")


def test_install(tmp_path):
    text = em.install_extended_memory(tmp_path).read_text()
    assert f"@nsobid-{em.BUILD_ID}" in text
    assert "007D5FB8 0060BC52" in text and "007D6064 0820BC52" in text


def test_rejects_oversize():
    with pytest.raises(ValueError):
        em.build_pchtxt(0x40000000)
