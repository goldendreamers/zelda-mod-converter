"""Post-conversion Switch BFRES repair utilities.

Fixes a known upstream BfresLibrary.ChangePlatform bug where FVTX VertexAttribArray
entries are sorted by BufferIndex while the companion ResDict (AttribDict) keeps the
original Wii U attribute order. On Nintendo Switch (nn::g3d::ResVertex), the shader
resolves attribute names (_p0, _n0, _i0, _w0, _u0, ...) via AttribDict node indices
into VertexAttribArray; when the two orders diverge, bone indices (_i0) and weights
(_w0) read UVs/bitangents, stretching/exploding skinned character meshes in-game.

Because every 16-byte Switch VertexAttrib struct has one relocated pointer at +0x00
(nameOff) and non-relocated metadata at +0x08 (format/offset/bufferIndex/pad),
permuting the 16-byte structs in-place to match AttribDict order is lossless and
keeps the Switch RelocationTable (_RLT) 100% valid.
"""

from __future__ import annotations

import struct
from pathlib import Path

import oead

SWITCH_FRES_MAGIC = b"FRES    "
YAZ0_MAGIC = b"Yaz0"

# Switch FRES v0.5.0.3 (BotW) binary layout constants
_FRES_MIN_HEADER = 0xC8
_FRES_MODEL_ARR_OFF = 0x28
_FRES_MODEL_COUNT_OFF = 0xBC
_FMDL_SIZE = 0x78
_FMDL_FVTX_OFF = 0x28
_FMDL_FVTX_COUNT_OFF = 0x68
_FVTX_SIZE = 0x60
_FVTX_ATTR_ARR_OFF = 0x10
_FVTX_ATTR_DICT_OFF = 0x18
_FVTX_ATTR_COUNT_OFF = 0x54
_VERTEX_ATTRIB_SIZE = 16


def _read_fres_string(buf: bytes | bytearray, offset: int) -> str | None:
    if offset <= 0 or offset + 2 > len(buf):
        return None
    slen = struct.unpack_from("<H", buf, offset)[0]
    end = offset + 2 + slen
    if end > len(buf):
        return None
    return bytes(buf[offset + 2 : end]).decode("ascii", "replace")


def _iter_switch_fvtx_blocks(buf: bytes | bytearray):
    """Yield (model_idx, fvtx_idx, attr_arr_off, attr_dict_off, attr_cnt) for a Switch FRES."""
    if len(buf) < _FRES_MIN_HEADER or buf[:8] != SWITCH_FRES_MAGIC:
        return
    mdl_arr = struct.unpack_from("<Q", buf, _FRES_MODEL_ARR_OFF)[0]
    num_models = struct.unpack_from("<H", buf, _FRES_MODEL_COUNT_OFF)[0]
    if mdl_arr == 0 or num_models == 0:
        return
    if mdl_arr + num_models * _FMDL_SIZE > len(buf):
        return

    for m_idx in range(num_models):
        fmdl = mdl_arr + m_idx * _FMDL_SIZE
        if buf[fmdl : fmdl + 4] != b"FMDL":
            continue
        fvtx_off = struct.unpack_from("<Q", buf, fmdl + _FMDL_FVTX_OFF)[0]
        num_fvtx = struct.unpack_from("<H", buf, fmdl + _FMDL_FVTX_COUNT_OFF)[0]
        if fvtx_off == 0 or num_fvtx == 0:
            continue
        if fvtx_off + num_fvtx * _FVTX_SIZE > len(buf):
            continue
        for v_idx in range(num_fvtx):
            vo = fvtx_off + v_idx * _FVTX_SIZE
            if buf[vo : vo + 4] != b"FVTX":
                continue
            attr_arr, attr_dict = struct.unpack_from("<QQ", buf, vo + _FVTX_ATTR_ARR_OFF)
            attr_cnt = buf[vo + _FVTX_ATTR_COUNT_OFF]
            if attr_arr == 0 or attr_dict == 0 or attr_cnt == 0:
                continue
            if attr_arr + attr_cnt * _VERTEX_ATTRIB_SIZE > len(buf):
                continue
            if attr_dict + 8 + (attr_cnt + 1) * 16 > len(buf):
                continue
            dict_cnt = struct.unpack_from("<I", buf, attr_dict + 4)[0]
            if dict_cnt != attr_cnt:
                continue
            yield m_idx, v_idx, attr_arr, attr_dict, attr_cnt


def _read_fvtx_names(
    buf: bytes | bytearray, attr_arr: int, attr_dict: int, attr_cnt: int
) -> tuple[list[str], list[str]] | None:
    arr_names: list[str] = []
    for k in range(attr_cnt):
        name_off = struct.unpack_from("<Q", buf, attr_arr + k * _VERTEX_ATTRIB_SIZE)[0]
        name = _read_fres_string(buf, name_off)
        if name is None:
            return None
        arr_names.append(name)

    dict_names: list[str] = []
    for k in range(1, attr_cnt + 1):
        name_off = struct.unpack_from("<Q", buf, attr_dict + 8 + k * 16 + 8)[0]
        name = _read_fres_string(buf, name_off)
        if name is None:
            return None
        dict_names.append(name)
    return arr_names, dict_names


def find_switch_bfres_fvtx_mismatches(raw: bytes) -> list[str]:
    """Return human-readable descriptions of any FVTX AttribArray/AttribDict order mismatches."""
    issues: list[str] = []
    for m_idx, v_idx, attr_arr, attr_dict, attr_cnt in _iter_switch_fvtx_blocks(raw):
        parsed = _read_fvtx_names(raw, attr_arr, attr_dict, attr_cnt)
        if parsed is None:
            continue
        arr_names, dict_names = parsed
        if arr_names != dict_names:
            issues.append(
                f"FMDL[{m_idx}].FVTX[{v_idx}] AttribArray {arr_names} != AttribDict {dict_names}"
            )
    return issues


def find_switch_bfres_fmat_issues(raw: bytes) -> list[str]:
    """Detect broken Switch FMAT materials (undersized VolatileFlags bitmask or unconverted uking_* RenderInfos)."""
    if len(raw) < _FRES_MIN_HEADER or raw[:8] != SWITCH_FRES_MAGIC:
        return []
    mdl_arr = struct.unpack_from("<Q", raw, _FRES_MODEL_ARR_OFF)[0]
    num_models = struct.unpack_from("<H", raw, _FRES_MODEL_COUNT_OFF)[0]
    if mdl_arr == 0 or num_models == 0 or mdl_arr + num_models * _FMDL_SIZE > len(raw):
        return []

    issues: list[str] = []
    for m_idx in range(num_models):
        fmdl = mdl_arr + m_idx * _FMDL_SIZE
        if raw[fmdl : fmdl + 4] != b"FMDL":
            continue
        mat_arr = struct.unpack_from("<Q", raw, fmdl + 0x48)[0]
        num_mats = struct.unpack_from("<H", raw, fmdl + 0x6C)[0]
        if mat_arr == 0 or num_mats == 0 or mat_arr + num_mats * 0xB8 > len(raw):
            continue
        for t_idx in range(num_mats):
            mo = mat_arr + t_idx * 0xB8
            if raw[mo : mo + 4] != b"FMAT":
                continue
            mname = _read_fres_string(raw, struct.unpack_from("<Q", raw, mo + 0x10)[0]) or f"mat[{t_idx}]"
            pcnt = struct.unpack_from("<H", raw, mo + 0xAA)[0]
            ri_cnt = struct.unpack_from("<H", raw, mo + 0xA6)[0]
            vf_off = struct.unpack_from("<Q", raw, mo + 0x80)[0]
            if pcnt > 0:
                need_vf = (pcnt + 7) // 8
                next_offs = [
                    struct.unpack_from("<Q", raw, mo + o)[0]
                    for o in (0x70, 0x78, 0x90, 0x98, 0x28, 0x38)
                ]
                later = [o for o in next_offs if o > vf_off]
                avail = (min(later) - vf_off) if (vf_off and later) else 0
                if vf_off == 0 or avail < need_vf:
                    issues.append(
                        f"FMDL[{m_idx}].FMAT[{mname}] VolatileFlags too small ({avail} B < {need_vf} B for {pcnt} params)"
                    )
            sa_off = struct.unpack_from("<Q", raw, mo + 0x28)[0]
            if 0 < sa_off <= len(raw) - 8:
                sa_arch = _read_fres_string(raw, struct.unpack_from("<Q", raw, sa_off)[0]) or ""
                if sa_arch.startswith("uking_") and ri_cnt < 24:
                    issues.append(
                        f"FMDL[{m_idx}].FMAT[{mname}] unconverted Wii U {sa_arch} material (RenderInfos={ri_cnt} < 24)"
                    )
    return issues


def repair_switch_bfres_fvtx_bytes(raw: bytes) -> tuple[bytes, int]:
    """Permute scrambled Switch FVTX VertexAttribArray entries in-place to match AttribDict order.

    Returns (possibly_updated_bytes, repaired_fvtx_count).
    """
    if len(raw) < _FRES_MIN_HEADER or raw[:8] != SWITCH_FRES_MAGIC:
        return raw, 0

    buf = bytearray(raw)
    repaired = 0
    for _, _, attr_arr, attr_dict, attr_cnt in _iter_switch_fvtx_blocks(buf):
        parsed = _read_fvtx_names(buf, attr_arr, attr_dict, attr_cnt)
        if parsed is None:
            continue
        arr_names, dict_names = parsed
        if arr_names == dict_names:
            continue
        if len(set(arr_names)) != attr_cnt or set(arr_names) != set(dict_names):
            continue

        by_name: dict[str, bytes] = {}
        for k, name in enumerate(arr_names):
            start = attr_arr + k * _VERTEX_ATTRIB_SIZE
            by_name[name] = bytes(buf[start : start + _VERTEX_ATTRIB_SIZE])

        for k, name in enumerate(dict_names):
            start = attr_arr + k * _VERTEX_ATTRIB_SIZE
            buf[start : start + _VERTEX_ATTRIB_SIZE] = by_name[name]
        repaired += 1

    if repaired == 0:
        return raw, 0
    return bytes(buf), repaired


def repair_switch_bfres_in_sarc(raw_sarc: bytes, depth: int = 0) -> tuple[bytes, int]:
    """Recursively repair any Switch BFRES nested inside a SARC archive."""
    if depth > 3 or not raw_sarc.startswith(b"SARC"):
        return raw_sarc, 0
    try:
        sarc = oead.Sarc(raw_sarc)
    except Exception:
        return raw_sarc, 0

    repaired_total = 0
    new_files: dict[str, bytes] = {}
    for entry in sarc.get_files():
        orig = bytes(entry.data)
        was_yaz0 = orig.startswith(YAZ0_MAGIC)
        try:
            dec = bytes(oead.yaz0.decompress(orig)) if was_yaz0 else orig
        except Exception:
            new_files[entry.name] = orig
            continue

        if dec.startswith(SWITCH_FRES_MAGIC):
            fixed, cnt = repair_switch_bfres_fvtx_bytes(dec)
            if cnt > 0:
                repaired_total += cnt
                new_files[entry.name] = bytes(oead.yaz0.compress(fixed)) if was_yaz0 else fixed
            else:
                new_files[entry.name] = orig
        elif dec.startswith(b"SARC") and depth < 3:
            fixed_sub, cnt = repair_switch_bfres_in_sarc(dec, depth + 1)
            if cnt > 0:
                repaired_total += cnt
                new_files[entry.name] = bytes(oead.yaz0.compress(fixed_sub)) if was_yaz0 else fixed_sub
            else:
                new_files[entry.name] = orig
        else:
            new_files[entry.name] = orig

    if repaired_total == 0:
        return raw_sarc, 0

    writer = oead.SarcWriter.from_sarc(sarc)
    writer.files.clear()
    for name, payload in new_files.items():
        writer.files[name] = payload
    _, out_bytes = writer.write()
    return bytes(out_bytes), repaired_total


def repair_switch_bfres_tree(root_dir: Path) -> tuple[int, int]:
    """Repair all Switch BFRES FVTX attribute-dict mismatches across a directory tree.

    Returns (repaired_file_count, repaired_fvtx_count).
    """
    repaired_files = 0
    repaired_fvtx = 0
    for path in sorted(root_dir.rglob("*")):
        if not path.is_file():
            continue
        raw = path.read_bytes()
        was_yaz0 = raw.startswith(YAZ0_MAGIC)
        try:
            dec = bytes(oead.yaz0.decompress(raw)) if was_yaz0 else raw
        except Exception:
            continue

        if dec.startswith(SWITCH_FRES_MAGIC):
            fixed, cnt = repair_switch_bfres_fvtx_bytes(dec)
            if cnt > 0:
                path.write_bytes(bytes(oead.yaz0.compress(fixed)) if was_yaz0 else fixed)
                repaired_files += 1
                repaired_fvtx += cnt
        elif dec.startswith(b"SARC"):
            fixed_sarc, cnt = repair_switch_bfres_in_sarc(dec)
            if cnt > 0:
                path.write_bytes(bytes(oead.yaz0.compress(fixed_sarc)) if was_yaz0 else fixed_sarc)
                repaired_files += 1
                repaired_fvtx += cnt

    return repaired_files, repaired_fvtx
