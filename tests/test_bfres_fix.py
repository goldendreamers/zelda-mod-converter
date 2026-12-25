"""Tests for Switch BFRES FVTX VertexAttribArray / AttribDict order repair & validation."""

from __future__ import annotations

import struct
from pathlib import Path

import oead

from zelda_mod_converter.bfres_fix import (
    find_switch_bfres_fmat_issues,
    find_switch_bfres_fvtx_mismatches,
    repair_switch_bfres_fvtx_bytes,
    repair_switch_bfres_tree,
)
from zelda_mod_converter.models import Game, Platform
from zelda_mod_converter.validator import validate_output_tree


def _build_synthetic_switch_fres(
    arr_attrs: list[tuple[str, int, int, int]],
    dict_order: list[str],
) -> bytes:
    """Build a minimal valid Switch FRES v0.5.0.3 binary with 1 FMDL and 1 FVTX."""
    # Layout:
    # 0x000: FRES header (0xD0 bytes)
    # 0x0D0: FMDL[0] (0x78 bytes)
    # 0x148: FVTX[0] (0x60 bytes)
    # 0x1A8: VertexAttribArray (N * 16 bytes)
    # after: AttribDict (8 + (N+1) * 16 bytes)
    # after: string pool (u16 len + ascii + nul, aligned to 4)
    n = len(arr_attrs)
    fmdl_off = 0xD0
    fvtx_off = fmdl_off + 0x78
    attr_arr_off = fvtx_off + 0x60
    attr_dict_off = attr_arr_off + n * 16
    str_pool_off = attr_dict_off + 8 + (n + 1) * 16

    # Build string pool
    str_offs: dict[str, int] = {}
    str_blob = bytearray()
    for name in sorted(set(dict_order) | {a[0] for a in arr_attrs}):
        str_offs[name] = str_pool_off + len(str_blob)
        enc = name.encode("ascii")
        str_blob += struct.pack("<H", len(enc)) + enc + b"\x00"
        while len(str_blob) % 4:
            str_blob += b"\x00"

    total_len = str_pool_off + len(str_blob)
    buf = bytearray(total_len)

    # FRES header
    buf[0:8] = b"FRES    "
    struct.pack_into("<I", buf, 0x08, 0x00050003)
    struct.pack_into("<HBB", buf, 0x0C, 0xFEFF, 0x0C, 0x00)
    struct.pack_into("<Q", buf, 0x28, fmdl_off)
    struct.pack_into("<H", buf, 0xBC, 1)  # num_models = 1

    # FMDL[0]
    buf[fmdl_off : fmdl_off + 4] = b"FMDL"
    struct.pack_into("<Q", buf, fmdl_off + 0x28, fvtx_off)
    struct.pack_into("<H", buf, fmdl_off + 0x68, 1)  # num_fvtx = 1

    # FVTX[0]
    buf[fvtx_off : fvtx_off + 4] = b"FVTX"
    struct.pack_into("<QQ", buf, fvtx_off + 0x10, attr_arr_off, attr_dict_off)
    buf[fvtx_off + 0x54] = n

    # VertexAttribArray (each 16 bytes: u64 nameOff, u32 format, u16 offset, u8 bufIdx, u8 pad)
    for k, (name, fmt, off, bidx) in enumerate(arr_attrs):
        struct.pack_into("<QIHBB", buf, attr_arr_off + k * 16, str_offs[name], fmt, off, bidx, 0)

    # AttribDict (u32 0, u32 count, root node, then N nodes)
    struct.pack_into("<II", buf, attr_dict_off, 0, n)
    struct.pack_into("<IHHQ", buf, attr_dict_off + 8, 0xFFFFFFFF, 0, 0, 0)
    for k, name in enumerate(dict_order, 1):
        struct.pack_into("<IHHQ", buf, attr_dict_off + 8 + k * 16, k, 0, 0, str_offs[name])

    buf[str_pool_off : str_pool_off + len(str_blob)] = str_blob
    return bytes(buf)


def test_repair_scrambled_fvtx_attrib_array_and_validator(tmp_path: Path) -> None:
    # Mimics BfresLibrary sorting VertexAttribArray by BufferIndex while AttribDict stays Wii U order
    wiiu_dict_order = ["_p0", "_n0", "_t0", "_b0", "_u0", "_u1", "_i0", "_w0"]
    scrambled_arr = [
        ("_p0", 0x1505, 0, 0),
        ("_w0", 0x0B01, 0, 1),
        ("_i0", 0x0B03, 4, 1),
        ("_n0", 0x0E02, 0, 2),
        ("_t0", 0x0B02, 4, 2),
        ("_u0", 0x1201, 8, 2),
        ("_u1", 0x1201, 12, 2),
        ("_b0", 0x0B02, 0, 3),
    ]
    broken = _build_synthetic_switch_fres(scrambled_arr, wiiu_dict_order)

    # Validator catches scrambled FVTX before repair
    mismatches = find_switch_bfres_fvtx_mismatches(broken)
    assert len(mismatches) == 1
    assert "_w0" in mismatches[0]

    model_file = tmp_path / "romfs" / "Model" / "Npc_Test.sbfres"
    model_file.parent.mkdir(parents=True)
    model_file.write_bytes(bytes(oead.yaz0.compress(broken)))

    pre_report = validate_output_tree(tmp_path, Game.BOTW, Platform.SWITCH)
    assert not pre_report.passed
    assert any("Scrambled Switch BFRES FVTX" in i for i in pre_report.issues)

    # Repair in-place across tree
    rep_files, rep_fvtx = repair_switch_bfres_tree(tmp_path)
    assert rep_files == 1
    assert rep_fvtx == 1

    # Validator passes after repair, and every VertexAttrib format/offset/bufIdx followed its name
    post_report = validate_output_tree(tmp_path, Game.BOTW, Platform.SWITCH)
    assert post_report.passed, post_report.issues

    repaired_raw = bytes(oead.yaz0.decompress(model_file.read_bytes()))
    assert len(repaired_raw) == len(broken)
    expected_by_name = {name: (fmt, off, bidx) for name, fmt, off, bidx in scrambled_arr}
    attr_arr_off = 0xD0 + 0x78 + 0x60
    for k, expected_name in enumerate(wiiu_dict_order):
        noff, fmt, off, bidx, _ = struct.unpack_from("<QIHBB", repaired_raw, attr_arr_off + k * 16)
        slen = struct.unpack_from("<H", repaired_raw, noff)[0]
        got_name = repaired_raw[noff + 2 : noff + 2 + slen].decode("ascii")
        assert got_name == expected_name
        assert (fmt, off, bidx) == expected_by_name[expected_name]


def test_repair_nested_bfres_inside_sarc(tmp_path: Path) -> None:
    dict_order = ["_p0", "_n0", "_i0", "_w0"]
    scrambled = [
        ("_p0", 0x1505, 0, 0),
        ("_w0", 0x0B01, 0, 1),
        ("_i0", 0x0B03, 4, 1),
        ("_n0", 0x0E02, 0, 2),
    ]
    broken = _build_synthetic_switch_fres(scrambled, dict_order)

    writer = oead.SarcWriter(oead.Endianness.Little)
    writer.files["Model/Inner.sbfres"] = bytes(oead.yaz0.compress(broken))
    _, sarc_bytes = writer.write()

    pack_path = tmp_path / "romfs" / "Event" / "Custom.sbeventpack"
    pack_path.parent.mkdir(parents=True)
    pack_path.write_bytes(bytes(oead.yaz0.compress(bytes(sarc_bytes))))

    rep_files, rep_fvtx = repair_switch_bfres_tree(tmp_path)
    assert rep_files == 1
    assert rep_fvtx == 1

    post_report = validate_output_tree(tmp_path, Game.BOTW, Platform.SWITCH)
    assert post_report.passed, post_report.issues


def test_repair_skips_clean_and_non_model_fres() -> None:
    clean_order = ["_p0", "_n0", "_u0"]
    clean = _build_synthetic_switch_fres([("_p0", 0x1505, 0, 0), ("_n0", 0x0E02, 0, 1), ("_u0", 0x1201, 4, 1)], clean_order)
    out, cnt = repair_switch_bfres_fvtx_bytes(clean)
    assert cnt == 0
    assert out == clean

    # Non-model Switch FRES (e.g. .Tex.sbfres with num_models == 0)
    tex_hdr = bytearray(0x100)
    tex_hdr[0:8] = b"FRES    "
    out2, cnt2 = repair_switch_bfres_fvtx_bytes(bytes(tex_hdr))
    assert cnt2 == 0
    assert out2 == bytes(tex_hdr)


def test_convert_mod_automatically_repairs_scrambled_switch_bfres(tmp_path: Path) -> None:
    import zipfile
    from zelda_mod_converter.converter import ConversionTarget, convert_mod

    dict_order = ["_p0", "_n0", "_t0", "_b0", "_u0", "_i0", "_w0"]
    scrambled = [
        ("_p0", 0x1505, 0, 0),
        ("_w0", 0x0B01, 0, 1),
        ("_i0", 0x0B03, 4, 1),
        ("_n0", 0x0E02, 0, 2),
        ("_t0", 0x0B02, 4, 2),
        ("_u0", 0x1201, 8, 2),
        ("_b0", 0x0B02, 0, 3),
    ]
    broken = _build_synthetic_switch_fres(scrambled, dict_order)

    src_dir = tmp_path / "broken_mod"
    mdl = src_dir / "romfs" / "Model" / "Npc_Test.sbfres"
    mdl.parent.mkdir(parents=True)
    mdl.write_bytes(bytes(oead.yaz0.compress(broken)))

    res = convert_mod(
        source_path=src_dir,
        target=ConversionTarget.parse("botw_switch_1.5.0"),
        output_dir=tmp_path / "out",
    )
    assert res.validation_passed, res.validation_issues
    assert any("Repaired 1 scrambled Switch BFRES FVTX" in w for w in res.warnings)
    with zipfile.ZipFile(res.output_zip_path, "r") as zf:
        fixed_raw = bytes(oead.yaz0.decompress(zf.read("romfs/Model/Npc_Test.sbfres")))
        assert find_switch_bfres_fvtx_mismatches(fixed_raw) == []


def test_find_switch_bfres_fmat_issues_catches_undersized_volatile_flags_and_low_renderinfos() -> None:
    buf = bytearray(0x280)
    buf[0:8] = b"FRES    "
    struct.pack_into("<Q", buf, 0x28, 0xD0)
    struct.pack_into("<H", buf, 0xBC, 1)

    buf[0xD0:0xD4] = b"FMDL"
    struct.pack_into("<Q", buf, 0xD0 + 0x48, 0x148)
    struct.pack_into("<H", buf, 0xD0 + 0x6C, 1)

    buf[0x148:0x14C] = b"FMAT"
    s_mat = b"lambert1"
    s_arch = b"uking_mat"
    struct.pack_into("<H", buf, 0x220, len(s_mat))
    buf[0x222 : 0x222 + len(s_mat)] = s_mat
    struct.pack_into("<H", buf, 0x234, len(s_arch))
    buf[0x236 : 0x236 + len(s_arch)] = s_arch

    struct.pack_into("<Q", buf, 0x148 + 0x10, 0x220)
    struct.pack_into("<Q", buf, 0x148 + 0x28, 0x210)
    struct.pack_into("<Q", buf, 0x148 + 0x80, 0x200)
    struct.pack_into("<Q", buf, 0x148 + 0x90, 0x208)
    struct.pack_into("<H", buf, 0x148 + 0xA6, 16)
    struct.pack_into("<H", buf, 0x148 + 0xAA, 65)
    struct.pack_into("<Q", buf, 0x210, 0x234)

    issues = find_switch_bfres_fmat_issues(bytes(buf))
    assert any("VolatileFlags too small" in i for i in issues), issues
    assert any("unconverted Wii U uking_mat" in i for i in issues), issues

    struct.pack_into("<Q", buf, 0x148 + 0x90, 0x210)
    struct.pack_into("<Q", buf, 0x148 + 0x28, 0x218)
    struct.pack_into("<Q", buf, 0x218, 0x234)
    struct.pack_into("<H", buf, 0x148 + 0xA6, 32)
    assert find_switch_bfres_fmat_issues(bytes(buf)) == []

