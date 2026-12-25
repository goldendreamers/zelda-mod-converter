"""Optional bridge to UBOTW-Converter, BCML, UKMM, and HKXConvert for BotW conversion.

UBOTW-Converter (GPL-3, github.com/Nitr4m12/UltimateBotWConverter) and BCML need
Python 3.8 and Mono, so they live in an isolated environment and run as subprocesses.
Expected launcher: ~/.local/share/ubotw/convert_to_switch (override with $ZMC_UBOTW).
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Callable, Sequence

from .unpacker import stage_mod

UBOTW_TIMEOUT_SECONDS = 3600

_BCML_MERGE_SCRIPT = """
import json, shutil, sys
from pathlib import Path
from bcml import install, util

out_base = Path(sys.argv[1])
bnp_paths = [Path(p) for p in sys.argv[2:]]

mods_dir = util.get_data_dir() / "mods_nx"
if mods_dir.exists():
    shutil.rmtree(mods_dir, ignore_errors=True)

def _default_selects(bnp_p: Path):
    try:
        tmp = install.open_mod(bnp_p)
        try:
            info_p = tmp / "info.json"
            if not info_p.is_file() or not (tmp / "options").is_dir():
                return None
            info = json.loads(info_p.read_text(encoding="utf-8", errors="replace"))
            opts = info.get("options")
            if not isinstance(opts, dict):
                return None
            sel = []
            for m in opts.get("multi") or []:
                if isinstance(m, dict) and m.get("folder") and m.get("default"):
                    sel.append(str(m["folder"]))
            singles = opts.get("single") or []
            if isinstance(singles, list) and singles:
                if all(isinstance(s, dict) and "folder" in s for s in singles):
                    chosen = [str(s["folder"]) for s in singles if s.get("default")]
                    sel.append(chosen[0] if chosen else str(singles[0]["folder"]))
                else:
                    for grp in singles:
                        if isinstance(grp, dict) and isinstance(grp.get("options"), list) and grp["options"]:
                            items = [x for x in grp["options"] if isinstance(x, dict) and x.get("folder")]
                            if items:
                                chosen = [str(x["folder"]) for x in items if x.get("default")]
                                sel.append(chosen[0] if chosen else str(items[0]["folder"]))
            return sel or None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    except Exception:
        return None

util.get_hash_table(True)
try:
    for idx, bnp_path in enumerate(bnp_paths):
        is_last = (idx == len(bnp_paths) - 1)
        sel = _default_selects(bnp_path)
        install.install_mod(bnp_path, selects=sel, merge_now=is_last)
    install.export(out_base, standalone=False)
finally:
    if mods_dir.exists():
        shutil.rmtree(mods_dir, ignore_errors=True)
"""

_BATCH_ASSETS_SCRIPT = """
import os, struct, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import oead

root = Path(sys.argv[1])
sp = Path(sys.argv[2])
dump_root = Path(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else None
hkx_bin = sp / "ubotw_converter" / "HKXConvert"

# Load Mono + BfresLibrary.dll once for the entire directory tree
from pythonnet import load
load("mono")
import clr
clr.AddReference(str(sp / "ubotw_converter" / "dotnet_libs" / "BfresLibrary"))
from System import Array, Byte, Single
from System.Collections.Generic import List
from System.IO import MemoryStream
from BfresLibrary import ResFile, MaterialAnimData, ShaderParam, ShaderParamType, AnimConstant, DWord
from BfresLibrary.PlatformConverters import ConverterHandle

from ubotw_converter.bars_py import bars, bcf_converter
from ubotw_converter.bflim_convertor import bntx_dds_injector as bntx

stats = {"bfres": 0, "bfres_err": 0, "havok": 0, "bars": 0, "bflim": 0}

def is_wiiu_havok(data: bytes) -> bool:
    return data.startswith(b"W\\xe0\\xe0W\\x10\\xc0\\xc0\\x10") and len(data) >= 20 and data[16] == 4

def convert_hkx_bytes(data: bytes, name: str):
    if not hkx_bin.is_file():
        return None
    base_name = Path(name).name
    suf = Path(base_name).suffix
    # Strip Yaz0 '.s' prefix so HKXConvert recognizes .hksc / .hknm2 / .hktmrb
    if len(suf) > 2 and suf.lower().startswith(".s"):
        base_name = base_name[:-len(suf)] + "." + suf[2:]
    with tempfile.TemporaryDirectory(prefix="hkx_") as td:
        p = Path(td) / base_name
        p.write_bytes(data)
        r1 = subprocess.run([str(hkx_bin), "hkx2json", str(p)], capture_output=True, text=True)
        j = p.with_suffix(".json")
        # Some .hkrb files actually contain StaticCompoundInfo and require .hksc mode
        if (r1.returncode != 0 or not j.exists()) and "StaticCompoundInfo" in (r1.stderr + r1.stdout):
            p_sc = p.with_suffix(".hksc")
            p_sc.write_bytes(data)
            r1 = subprocess.run([str(hkx_bin), "hkx2json", str(p_sc)], capture_output=True, text=True)
            p = p_sc
            j = p.with_suffix(".json")
        if r1.returncode != 0 or not j.exists():
            return None
        out = Path(td) / (p.name + ".nx")
        r2 = subprocess.run([str(hkx_bin), "json2hkx", "--nx", str(j), str(out)], capture_output=True, text=True)
        if r2.returncode != 0 or not out.exists():
            return None
        return out.read_bytes()

def convert_bfres_bytes(dec: bytes, filename: str, tex2_dec=None):
    try:
        return _convert_bfres_once(dec, filename, tex2_dec)
    except Exception:
        if tex2_dec is not None:
            # Fallback when companion .Tex2 has corrupt/mismatched mipmaps: convert mip0 cleanly from .Tex1
            return _convert_bfres_once(dec, filename, None)
        raise

def _convert_bfres_once(dec: bytes, filename: str, tex2_dec=None):
    res_file = ResFile(MemoryStream(dec))
    stem = Path(filename).stem
    if ".Tex1." in filename:
        if tex2_dec is not None:
            mips = [i.MipCount for i in list(res_file.Textures.Values)]
            if mips and max(mips) > 1:
                res_t2 = ResFile(MemoryStream(tex2_dec))
                for tex in list(res_t2.Textures.Values):
                    if res_file.Textures.ContainsKey(tex.Name):
                        res_file.Textures[tex.Name].MipSwizzle = tex.Swizzle
                        res_file.Textures[tex.Name].MipData = tex.MipData
        stem = stem.replace(".Tex1", ".Tex")
        res_file.Name = stem
    for t in list(res_file.Textures.Values):
        if t.MipData is None or len(bytes(t.MipData)) == 0:
            t.MipCount = 1
            t.MipData = Array[Byte]([])
    if not res_file.IsPlatformSwitch:
        # MaterialConverterBOTW expects gsys_alpha_test_ref_value on every material; Wii U
        # models like Model/Terrain.sbfres (Horizon/lambert1, TeraRoute/Opaque) omit it while
        # Switch vanilla includes it (0.5f). Pre-injecting it lets full BOTW material
        # conversion run instead of falling back to DEFAULT (which drops 16 Switch RenderInfos
        # and crashes gsys::ModelShader::fillMaterialUniformBlock).
        for mdl in list(res_file.Models.Values):
            for mat in list(mdl.Materials.Values):
                if not mat.ShaderParams.ContainsKey("gsys_alpha_test_ref_value"):
                    sp_param = ShaderParam()
                    sp_param.Name = "gsys_alpha_test_ref_value"
                    sp_param.Type = ShaderParamType.Float
                    sp_param.DataValue = Single(0.5)
                    mat.ShaderParams.Add("gsys_alpha_test_ref_value", sp_param)
                # Ensure VolatileFlags bitmask covers every ShaderParam (8-byte aligned);
                # otherwise Switch nn::g3d::MaterialObj::ConvertDirtyParams reads past the
                # bitmask into SamplerSlotArray (0xFF...) and jumps out-of-bounds!
                need_vf = ((mat.ShaderParams.Count + 63) // 64) * 8
                cur_vf = bytes(mat.VolatileFlags) if mat.VolatileFlags is not None else b""
                if len(cur_vf) < need_vf:
                    mat.VolatileFlags = Array[Byte](cur_vf + b"\\x00" * (need_vf - len(cur_vf)))
        try:
            res_file.ChangePlatform(True, 4096, 0, 5, 0, 3, ConverterHandle.BOTW)
        except Exception as exc:
            if "MaterialConverterBOTW" in str(exc) or "KeyNotFoundException" in str(exc):
                print(f"BFRES_WARN {filename}: BOTW material converter failed ({exc}), using DEFAULT", file=sys.stderr)
                res_file = ResFile(MemoryStream(dec))
                if ".Tex1." in filename:
                    res_file.Name = stem
                for t in list(res_file.Textures.Values):
                    if t.MipData is None or len(bytes(t.MipData)) == 0:
                        t.MipCount = 1
                        t.MipData = Array[Byte]([])
                res_file.ChangePlatform(True, 4096, 0, 5, 0, 3, ConverterHandle.DEFAULT)
            else:
                raise
        for attr in ("ShaderParamAnims", "ColorAnims", "TexSrtAnims", "TexPatternAnims", "MaterialAnims"):
            d = getattr(res_file, attr, None)
            if d is None:
                continue
            for anim in list(d.Values):
                if anim.MaterialAnimDataList is None:
                    anim.MaterialAnimDataList = List[MaterialAnimData]()
                # Fix BfresLibrary Wii U -> Switch TexPatternAnim bug where constant
                # PatternAnimInfos (CurveIndex == -1) keep BeginConstant=65535 (0xFFFF)
                # and md.Constants stays empty instead of holding the BaseDataList constant.
                if attr == "TexPatternAnims":
                    for md in list(anim.MaterialAnimDataList):
                        if md.PatternAnimInfos is None:
                            continue
                        if md.Constants is None:
                            md.Constants = List[AnimConstant]()
                        base = list(md.BaseDataList) if md.BaseDataList is not None else []
                        for p_idx, pi in enumerate(list(md.PatternAnimInfos)):
                            if pi.CurveIndex < 0 and pi.BeginConstant == 65535:
                                ac = AnimConstant()
                                ac.AnimDataOffset = 0
                                val = DWord()
                                val.Int32 = int(base[p_idx]) if p_idx < len(base) else 0
                                ac.Value = val
                                pi.BeginConstant = md.Constants.Count
                                md.Constants.Add(ac)
        res_file.Alignment = 0x08 if filename.lower().endswith(".bcamanim") else 0x0C
        mem = MemoryStream()
        res_file.Save(mem)
        return bytes(mem.ToArray()), stem
    return dec, stem

def get_stock_bars_tracks(bars_name: str, pack_name=None):
    if dump_root is None:
        return {}
    cand = dump_root / "Sound" / "Resource" / bars_name
    if cand.is_file():
        tracks, _ = bars.get_bars_tracks(bytearray(cand.read_bytes()))
        return tracks
    if pack_name:
        pk = dump_root / "Pack" / pack_name
        if pk.is_file():
            try:
                s = oead.Sarc(pk.read_bytes())
                f = s.get_file(f"Sound/Resource/{bars_name}")
                if f is not None:
                    tracks, _ = bars.get_bars_tracks(bytearray(f.data))
                    return tracks
            except Exception:
                pass
    return {}

def convert_bars_bytes(raw: bytes, bars_name: str, pack_name=None):
    # Parse original track payloads & offsets before converting container metadata
    orig_tracks, orig_offsets = bars.get_bars_tracks(bytearray(raw))
    orig_count = len(orig_tracks)
    by_offset = {}
    for tname, tdata in orig_tracks.items():
        off = orig_offsets.get(tname)
        if off is not None and off not in by_offset:
            by_offset[off] = (tname, bytes(tdata))

    # Convert BARS header, CRC table, TRKStruct, and AMTA blocks to Switch LE first
    if len(raw) >= 10 and raw[8:10] == b"\\xfe\\xff":
        le_bars = bytearray(bars.convert_bars(bytearray(raw), "<"))
    else:
        le_bars = bytearray(raw)

    # Rebuild asset payload section with 64-byte alignment so Switch FSTP (+32 B) never overflows
    count = struct.unpack_from("<I", le_bars, 12)[0]
    trk_start = 16 + count * 4
    pairs = [struct.unpack_from("<II", le_bars, trk_start + i * 8) for i in range(count)]
    valid_aoffs = sorted({aoff for _, aoff in pairs if aoff < len(raw) and aoff in by_offset})

    if valid_aoffs:
        first_asset_off = valid_aoffs[0]
        rebuilt = bytearray(le_bars[:first_asset_off])
        stock_tracks = None
        offset_remap = {}
        for orig_off in valid_aoffs:
            tname, tdata = by_offset[orig_off]
            new_tdata = tdata
            if len(tdata) >= 6 and tdata[4:6] == b"\\xfe\\xff":
                magic = tdata[:4].decode("utf-8", errors="ignore")
                if magic == "FWAV":
                    new_tdata = bytes(bcf_converter.conv_file(bytearray(tdata), magic, "<"))
                elif magic == "FSTP":
                    conv = bytes(bcf_converter.conv_file(bytearray(tdata), magic, "<"))
                    if stock_tracks is None:
                        stock_tracks = get_stock_bars_tracks(bars_name, pack_name)
                    if tname in stock_tracks and len(stock_tracks[tname]) == len(conv):
                        new_tdata = bytes(stock_tracks[tname])
                    else:
                        new_tdata = conv
            while len(rebuilt) % 64:
                rebuilt.append(0)
            offset_remap[orig_off] = len(rebuilt)
            rebuilt.extend(new_tdata)

        for i, (amta_off, aoff) in enumerate(pairs):
            new_aoff = offset_remap.get(aoff, aoff)
            if new_aoff != aoff:
                struct.pack_into("<I", rebuilt, trk_start + i * 8 + 4, new_aoff)
        struct.pack_into("<I", rebuilt, 4, len(rebuilt))
        out_b = bytes(rebuilt)
    else:
        out_b = bytes(le_bars)

    # Sanity-check converted BARS: every track must still parse as Switch LE
    check_tracks, _ = bars.get_bars_tracks(bytearray(out_b))
    if len(check_tracks) != orig_count or b"AMTA\\xfe\\xff" in out_b or b"FWAV\\xfe\\xff" in out_b or b"FSTP\\xfe\\xff" in out_b:
        raise ValueError(f"BARS validation failed for {bars_name} ({len(check_tracks)}/{orig_count} tracks)")
    return out_b

def inject_bflim_safe(bntx_path: Path, bflim_path: Path) -> bool:
    # Inject a Wii U .bflim into Switch __Combined.bntx using Block-Linear tileMode=0 without overflowing
    from ubotw_converter.bflim_convertor import bntx as BNTX, bflim_extract
    inb = bflim_path.read_bytes()
    flim = bflim_extract.readFLIM(inb)
    _, _, textures, tex_names = BNTX.read(bntx_path)
    tex_map = dict(zip(tex_names, textures))
    stem = bflim_path.stem
    if stem not in tex_map:
        return False
    orig = tex_map[stem]
    srgb = (orig.format & 0xFF) == 6
    sparse_binding = bool(orig.sparseBinding)
    sparse_residency = bool(orig.sparseResidency)
    # Match original Switch tileMode (0 = Block-Linear); never write Linear (1) into Block-Linear slots
    tex_ = BNTX.inject(
        orig,
        orig.tileMode,
        srgb,
        sparse_binding,
        sparse_residency,
        orig.imageSize,
        flim,
    )
    if not tex_:
        return False
    # Never overflow the original texture buffer slot in __Combined.bntx
    if len(tex_.data[0]) > orig.imageSize:
        return False
    BNTX.writeTex(bntx_path, tex_, orig.imageSize, orig.numMips)
    return True

def convert_sblarc_bytes(raw_sarc: bytes, rel_name: str, pack_name=None):
    s = oead.Sarc(raw_sarc)
    files = {f.name: bytes(f.data) for f in s.get_files()}
    bflims = [k for k in files if k.lower().endswith(".bflim")]
    if not bflims:
        return raw_sarc, False

    bntx_key = "timg/__Combined.bntx"
    bntx_data = files.get(bntx_key)
    if bntx_data is None and dump_root is not None and pack_name:
        pk = dump_root / "Pack" / pack_name
        if pk.is_file():
            try:
                ps = oead.Sarc(pk.read_bytes())
                sf = ps.get_file(rel_name)
                if sf is not None:
                    sd = bytes(sf.data)
                    if sd.startswith(b"Yaz0"):
                        sd = bytes(oead.yaz0.decompress(sd))
                    sub = oead.Sarc(sd)
                    bf = sub.get_file(bntx_key)
                    if bf is not None:
                        bntx_data = bytes(bf.data)
            except Exception:
                pass

    with tempfile.TemporaryDirectory(prefix="bflim_") as td:
        td_path = Path(td)
        if bntx_data is not None:
            bntx_path = td_path / "__Combined.bntx"
            bntx_path.write_bytes(bntx_data)
            for k in bflims:
                bf_path = td_path / Path(k).name
                bf_path.write_bytes(files[k])
                try:
                    if inject_bflim_safe(bntx_path, bf_path):
                        stats["bflim"] += 1
                except Exception as exc:
                    print(f"BFLIM_ERR {k}: {exc}", file=sys.stderr)
                finally:
                    dds = Path(f"{bf_path.stem}.dds")
                    if dds.exists():
                        dds.unlink()
                    if bf_path.exists():
                        bf_path.unlink()
            files[bntx_key] = bntx_path.read_bytes()

        # Always remove Wii U .bflim entries so Switch never tries to load them
        for k in bflims:
            files.pop(k, None)

    writer = oead.SarcWriter.from_sarc(s)
    writer.set_endianness(oead.Endianness.Little)
    writer.files.clear()
    for k, v in files.items():
        writer.files[k] = v
    _, out_sarc = writer.write()
    return bytes(out_sarc), True

def convert_sarc_recursive(raw_sarc: bytes, pack_name=None, depth=0):
    s = oead.Sarc(raw_sarc)
    items = {f.name: bytes(f.data) for f in s.get_files()}
    changed = False
    new_items = {}
    skip_keys = set()
    havok_jobs = []

    for name, orig in items.items():
        if name in skip_keys:
            continue
        if ".Tex2." in name:
            changed = True
            continue
        was_yaz0 = orig.startswith(b"Yaz0")
        try:
            dec = bytes(oead.yaz0.decompress(orig)) if was_yaz0 else orig
        except Exception:
            new_items[name] = orig
            continue

        if dec.startswith(b"FRES") and not dec.startswith(b"FRES    "):
            try:
                t2_dec = None
                t2_key = name.replace(".Tex1.", ".Tex2.") if ".Tex1." in name else None
                if t2_key and t2_key in items:
                    t2_raw = items[t2_key]
                    t2_dec = bytes(oead.yaz0.decompress(t2_raw)) if t2_raw.startswith(b"Yaz0") else t2_raw
                    skip_keys.add(t2_key)
                out_b, new_stem = convert_bfres_bytes(dec, name, t2_dec)
                out_name = str(Path(name).with_name(f"{new_stem}{Path(name).suffix}")) if ".Tex1." in name else name
                new_items[out_name] = bytes(oead.yaz0.compress(out_b)) if was_yaz0 else out_b
                stats["bfres"] += 1
                changed = True
            except Exception as exc:
                stats["bfres_err"] += 1
                print(f"BFRES_ERR {name}: {exc}", file=sys.stderr)
                new_items[name] = orig
        elif dec.startswith(b"BARS") and len(dec) >= 10 and (
            dec[8:10] == b"\\xfe\\xff" or b"FSTP\\xfe\\xff" in dec or b"FWAV\\xfe\\xff" in dec or b"AMTA\\xfe\\xff" in dec
        ):
            try:
                out_b = convert_bars_bytes(dec, Path(name).name, pack_name=pack_name)
                new_items[name] = bytes(oead.yaz0.compress(out_b)) if was_yaz0 else out_b
                stats["bars"] += 1
                changed = True
            except Exception as exc:
                print(f"BARS_ERR {name}: {exc}", file=sys.stderr)
                new_items[name] = orig
        elif dec.startswith(b"FSTM") and len(dec) >= 6 and dec[4:6] == b"\\xfe\\xff":
            try:
                out_b = bytes(bcf_converter.conv_file(dec, "FSTM", "<"))
                new_items[name] = bytes(oead.yaz0.compress(out_b)) if was_yaz0 else out_b
                stats["bars"] += 1
                changed = True
            except Exception as exc:
                print(f"BFSTM_ERR {name}: {exc}", file=sys.stderr)
                new_items[name] = orig
        elif is_wiiu_havok(dec):
            havok_jobs.append((name, dec, was_yaz0, orig))
        elif dec.startswith(b"SARC") and name.lower().endswith(".sblarc"):
            out_b, sub_changed = convert_sblarc_bytes(dec, name, pack_name=pack_name)
            if sub_changed:
                new_items[name] = bytes(oead.yaz0.compress(out_b)) if was_yaz0 else out_b
                changed = True
            else:
                new_items[name] = orig
        elif dec.startswith(b"SARC") and depth < 3:
            out_b, sub_changed = convert_sarc_recursive(dec, pack_name=pack_name, depth=depth + 1)
            if sub_changed:
                new_items[name] = bytes(oead.yaz0.compress(out_b)) if was_yaz0 else out_b
                changed = True
            else:
                new_items[name] = orig
        else:
            new_items[name] = orig

    if havok_jobs:
        if len(havok_jobs) == 1:
            name, dec, was_yaz0, orig = havok_jobs[0]
            conv = convert_hkx_bytes(dec, name)
            if conv:
                new_items[name] = bytes(oead.yaz0.compress(conv)) if was_yaz0 else conv
                stats["havok"] += 1
                changed = True
            else:
                new_items[name] = orig
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(havok_jobs))) as pool:
                futs = {pool.submit(convert_hkx_bytes, dec, name): (name, was_yaz0, orig) for name, dec, was_yaz0, orig in havok_jobs}
                for fut in as_completed(futs):
                    name, was_yaz0, orig = futs[fut]
                    conv = fut.result()
                    if conv:
                        new_items[name] = bytes(oead.yaz0.compress(conv)) if was_yaz0 else conv
                        stats["havok"] += 1
                        changed = True
                    else:
                        new_items[name] = orig

    if not changed:
        return raw_sarc, False
    writer = oead.SarcWriter.from_sarc(s)
    writer.set_endianness(oead.Endianness.Little)
    writer.files.clear()
    for k, v in new_items.items():
        writer.files[k] = v
    _, out_sarc = writer.write()
    return bytes(out_sarc), True

def convert_havok_only_sarc(raw_sarc: bytes):
    # Thread-safe Havok-only SARC converter (no Mono/BfresLibrary calls)
    s = oead.Sarc(raw_sarc)
    items = {f.name: bytes(f.data) for f in s.get_files()}
    changed = False
    new_items = {}
    cnt = 0
    for name, orig in items.items():
        was_yaz0 = orig.startswith(b"Yaz0")
        try:
            dec = bytes(oead.yaz0.decompress(orig)) if was_yaz0 else orig
        except Exception:
            new_items[name] = orig
            continue
        if is_wiiu_havok(dec):
            conv = convert_hkx_bytes(dec, name)
            if conv:
                new_items[name] = bytes(oead.yaz0.compress(conv)) if was_yaz0 else conv
                cnt += 1
                changed = True
            else:
                new_items[name] = orig
        elif dec.startswith(b"SARC") and b"W\\xe0\\xe0W\\x10\\xc0\\xc0\\x10" in dec:
            sub_b, sub_changed, sub_cnt = convert_havok_only_sarc(dec)
            if sub_changed:
                new_items[name] = bytes(oead.yaz0.compress(sub_b)) if was_yaz0 else sub_b
                cnt += sub_cnt
                changed = True
            else:
                new_items[name] = orig
        else:
            new_items[name] = orig
    if not changed:
        return raw_sarc, False, 0
    writer = oead.SarcWriter.from_sarc(s)
    writer.set_endianness(oead.Endianness.Little)
    writer.files.clear()
    for k, v in new_items.items():
        writer.files[k] = v
    _, out_sarc = writer.write()
    return bytes(out_sarc), True, cnt

all_files = sorted(p for p in root.rglob("*") if p.is_file())
total_files = max(1, len(all_files))
skip_paths = set()
top_havok_jobs = []
sarc_havok_jobs = []
done_count = 0
last_progress_t = 0.0
for idx, p in enumerate(all_files, 1):
    if p in skip_paths or not p.exists():
        done_count += 1
        continue
    if ".Tex2." in p.name or p.suffix.lower() == ".sstera":
        done_count += 1
        continue
    raw = p.read_bytes()
    was_yaz0 = raw.startswith(b"Yaz0")
    try:
        dec = bytes(oead.yaz0.decompress(raw)) if was_yaz0 else raw
    except Exception:
        done_count += 1
        continue

    if is_wiiu_havok(dec):
        top_havok_jobs.append((p, dec, was_yaz0))
        continue

    if dec.startswith(b"FRES") and not dec.startswith(b"FRES    "):
        try:
            tex2 = Path(str(p).replace(".Tex1.", ".Tex2.")) if ".Tex1." in p.name else None
            t2_dec = None
            if tex2 is not None and tex2.exists():
                t2_raw = tex2.read_bytes()
                t2_dec = bytes(oead.yaz0.decompress(t2_raw)) if t2_raw.startswith(b"Yaz0") else t2_raw
            out_bytes, new_stem = convert_bfres_bytes(dec, p.name, t2_dec)
            p.write_bytes(bytes(oead.yaz0.compress(out_bytes)) if was_yaz0 else out_bytes)
            if tex2 is not None:
                if tex2.exists():
                    tex2.unlink()
                    skip_paths.add(tex2)
                p.rename(p.with_name(f"{new_stem}{p.suffix}"))
            stats["bfres"] += 1
        except Exception as exc:
            stats["bfres_err"] += 1
            print(f"BFRES_ERR {p.name}: {exc}", file=sys.stderr)
    elif dec.startswith(b"BARS") and len(dec) >= 10 and (
        dec[8:10] == b"\\xfe\\xff" or b"FSTP\\xfe\\xff" in dec or b"FWAV\\xfe\\xff" in dec or b"AMTA\\xfe\\xff" in dec
    ):
        try:
            out_b = convert_bars_bytes(dec, p.name)
            p.write_bytes(bytes(oead.yaz0.compress(out_b)) if was_yaz0 else out_b)
            stats["bars"] += 1
        except Exception as exc:
            print(f"BARS_ERR {p.name}: {exc}", file=sys.stderr)
    elif dec.startswith(b"FSTM") and len(dec) >= 6 and dec[4:6] == b"\\xfe\\xff":
        try:
            out_b = bytes(bcf_converter.conv_file(dec, "FSTM", "<"))
            p.write_bytes(bytes(oead.yaz0.compress(out_b)) if was_yaz0 else out_b)
            stats["bars"] += 1
        except Exception as exc:
            print(f"BFSTM_ERR {p.name}: {exc}", file=sys.stderr)
    elif dec.startswith(b"SARC"):
        # Fast-path Havok-only SARCs (most .sbactorpack files) onto parallel worker threads (no Mono calls)
        if (
            p.suffix.lower() != ".sblarc"
            and b"W\\xe0\\xe0W\\x10\\xc0\\xc0\\x10" in dec
            and b"FRES" not in dec
            and b"BARS" not in dec
            and b"FSTM" not in dec
            and b"FLIM" not in dec
            and b".bflim" not in dec
            and b"Yaz0" not in dec
        ):
            sarc_havok_jobs.append((p, dec, was_yaz0))
            continue
        try:
            if p.suffix.lower() == ".sblarc":
                out_sarc, changed = convert_sblarc_bytes(dec, p.name)
            else:
                out_sarc, changed = convert_sarc_recursive(dec, pack_name=p.name, depth=0)
            if changed:
                p.write_bytes(bytes(oead.yaz0.compress(out_sarc)) if was_yaz0 else out_sarc)
        except Exception as exc:
            print(f"SARC_ERR {p.name}: {exc}", file=sys.stderr)

    done_count += 1
    now_t = time.monotonic()
    if done_count == 1 or done_count == total_files or (now_t - last_progress_t) >= 0.4:
        print(f"PROGRESS {done_count} {total_files}", flush=True)
        last_progress_t = now_t

if top_havok_jobs or sarc_havok_jobs:
    def _do_top_hkx(job):
        p, dec, was_yaz0 = job
        conv = convert_hkx_bytes(dec, p.name)
        if conv:
            p.write_bytes(bytes(oead.yaz0.compress(conv)) if was_yaz0 else conv)
            return 1
        return 0

    def _do_sarc_hkx(job):
        p, dec, was_yaz0 = job
        try:
            out_sarc, changed, cnt = convert_havok_only_sarc(dec)
            if changed:
                p.write_bytes(bytes(oead.yaz0.compress(out_sarc)) if was_yaz0 else out_sarc)
            return cnt
        except Exception as exc:
            print(f"SARC_HKX_ERR {p.name}: {exc}", file=sys.stderr)
            return 0

    workers = min(8, len(top_havok_jobs) + len(sarc_havok_jobs))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_do_top_hkx, job) for job in top_havok_jobs]
        futs.extend(pool.submit(_do_sarc_hkx, job) for job in sarc_havok_jobs)
        for fut in as_completed(futs):
            stats["havok"] += fut.result()
            done_count += 1
            now_t = time.monotonic()
            if done_count == total_files or (now_t - last_progress_t) >= 0.4:
                print(f"PROGRESS {done_count} {total_files}", flush=True)
                last_progress_t = now_t

for p in sorted(root.rglob("*.Tex2.*")):
    if p.is_file():
        p.unlink()

print(
    f"BATCH_OK bfres={stats['bfres']} bfres_err={stats['bfres_err']} "
    f"bars={stats['bars']} bflim={stats['bflim']} havok={stats['havok']}"
)
"""


def ubotw_launcher() -> Path:
    env = os.environ.get("ZMC_UBOTW")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local" / "share" / "ubotw" / "convert_to_switch"


def bcml_python() -> Path:
    env = os.environ.get("ZMC_BCML_PYTHON")
    if env:
        return Path(env).expanduser()
    return ubotw_launcher().parent / ".venv" / "bin" / "python"


def ukmm_binary() -> Path | None:
    env = os.environ.get("ZMC_UKMM")
    if env:
        p = Path(env).expanduser()
        return p if p.is_file() else None
    found = shutil.which("ukmm")
    if found:
        return Path(found)
    fallback = Path.home() / ".local" / "bin" / "ukmm"
    return fallback if fallback.is_file() else None


def ubotw_available() -> bool:
    launcher = ubotw_launcher()
    return launcher.is_file() and os.access(launcher, os.X_OK)


def bcml_available() -> bool:
    py = bcml_python()
    return py.is_file() and os.access(py, os.X_OK)


def ukmm_available() -> bool:
    return ukmm_binary() is not None and (Path.home() / ".config" / "ukmm" / "settings.yml").is_file()


def is_ukmm_mod(staged_root: Path) -> bool:
    return (staged_root / "meta.yml").is_file() and (staged_root / "manifest.yml").is_file()


_BNP_DUMMY_EXTS = {
    ".byml",
    ".sbyml",
    ".byaml",
    ".sbyaml",
    ".mubin",
    ".smubin",
    ".pack",
    ".sarc",
    ".ssarc",
    ".sbactorpack",
    ".sbeventpack",
    ".sblarc",
}


def extract_bnp_default_options(info_json: dict) -> list[tuple[str, str]]:
    """Return [(option_name, folder_name)] for all default-enabled modular BCML .bnp options."""
    opts = info_json.get("options")
    if not isinstance(opts, dict):
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in opts.get("multi") or []:
        if isinstance(m, dict) and m.get("folder") and m.get("default"):
            folder = str(m["folder"])
            if folder not in seen:
                seen.add(folder)
                out.append((str(m.get("name") or folder), folder))
    singles = opts.get("single") or []
    if isinstance(singles, list) and singles:
        if all(isinstance(s, dict) and "folder" in s for s in singles):
            chosen = [s for s in singles if s.get("default")]
            pick = chosen[0] if chosen else singles[0]
            folder = str(pick["folder"])
            if folder not in seen:
                seen.add(folder)
                out.append((str(pick.get("name") or folder), folder))
        else:
            for grp in singles:
                if isinstance(grp, dict) and isinstance(grp.get("options"), list):
                    items = [x for x in grp["options"] if isinstance(x, dict) and x.get("folder")]
                    if items:
                        chosen = [x for x in items if x.get("default")]
                        pick = chosen[0] if chosen else items[0]
                        folder = str(pick["folder"])
                        if folder not in seen:
                            seen.add(folder)
                            out.append((str(pick.get("name") or folder), folder))
    return out


def _pack_dir_as_bnp(src_dir: Path, dst_bnp: Path, info_dict: dict | None = None, *, skip_options: bool = False) -> bool:
    """Pack a staged BNP layer directory into a ZIP_STORED .bnp, stripping 0-byte dummy BYML/SARC files."""
    written = 0
    with zipfile.ZipFile(dst_bnp, "w", compression=zipfile.ZIP_STORED) as zout:
        if info_dict is not None:
            zout.writestr("info.json", json.dumps(info_dict, ensure_ascii=False, indent=2).encode("utf-8"))
        for fp in sorted(src_dir.rglob("*")):
            if not fp.is_file():
                continue
            rel = fp.relative_to(src_dir).as_posix()
            if info_dict is not None and rel == "info.json":
                continue
            if skip_options and (rel == "options" or rel.startswith("options/")):
                continue
            if fp.stat().st_size == 0 and fp.suffix.lower() in _BNP_DUMMY_EXTS:
                continue
            zout.write(fp, rel)
            if rel != "info.json":
                written += 1
    return written > 0


def prepare_wiiu_bnp_layers(source_bnp: Path, work_dir: Path) -> tuple[list[tuple[str, Path]], list[str]]:
    """Pre-sanitize a Wii U .bnp for UBOTW-Converter & split modular default options into standalone layers.

    1) Strips 0-byte dummy BYML/SARC files (e.g. `content/Actor/dummy.byml` used in modular BNPs)
       that crash `bcml.dev.convert_mod` with `oead.InvalidDataError: Invalid header`.
    2) Splits each default-enabled `options/<folder>/` into its own standalone `.bnp` layer so
       UBOTW-Converter converts every option's assets/logs (`actorinfo`, `deepmerge`, `packs`, etc.)
       and BCML merges them all in order.
    """
    stage_dir = work_dir / "bnp_inspect"
    staged = stage_mod(source_bnp, stage_dir)
    try:
        root = staged.root
        info_path = root / "info.json"
        info_dict: dict = {}
        if info_path.is_file():
            try:
                info_dict = json.loads(info_path.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                info_dict = {}

        default_opts = extract_bnp_default_options(info_dict)
        valid_opts = [
            (opt_name, opt_folder)
            for opt_name, opt_folder in default_opts
            if (root / "options" / opt_folder).is_dir()
        ]
        # Check whether base (outside options/ and excluding 0-byte dummies) has real mod files or non-rstb logs
        real_base_files = [
            fp
            for fp in root.rglob("*")
            if fp.is_file()
            and not fp.relative_to(root).as_posix().startswith("options/")
            and fp.relative_to(root).as_posix() not in {"info.json", "logs/rstb.json"}
            and not (fp.stat().st_size == 0 and fp.suffix.lower() in _BNP_DUMMY_EXTS)
        ]
        # If base has no real mod files and all multi options had default=false, pick the first valid multi option
        # so the user is not left with an empty no-op mod.
        if not valid_opts and not real_base_files and isinstance(info_dict.get("options"), dict):
            for m in info_dict["options"].get("multi") or []:
                if isinstance(m, dict) and m.get("folder"):
                    folder = str(m["folder"])
                    if (root / "options" / folder).is_dir():
                        valid_opts.append((str(m.get("name") or folder), folder))
                        break
        has_zero_dummies = any(
            fp.is_file() and fp.stat().st_size == 0 and fp.suffix.lower() in _BNP_DUMMY_EXTS
            for fp in root.rglob("*")
        )

        # Fast-path: no 0-byte dummy files and no modular options -> pass original BNP untouched
        if not valid_opts and not has_zero_dummies:
            return [("base", source_bnp)], []

        layers_dir = work_dir / "bnp_layers"
        layers_dir.mkdir(parents=True, exist_ok=True)
        layers: list[tuple[str, Path]] = []

        base_name = str(info_dict.get("name") or source_bnp.stem).strip()
        base_ver = str(info_dict.get("version") or "1.0.0").strip()

        if real_base_files or not valid_opts:
            base_info = dict(info_dict)
            base_info["options"] = {}
            base_bnp = layers_dir / "00_base.bnp"
            _pack_dir_as_bnp(root, base_bnp, base_info if info_dict else None, skip_options=True)
            layers.append(("base", base_bnp))

        included_names: list[str] = []
        for idx, (opt_name, opt_folder) in enumerate(valid_opts, 1):
            opt_dir = root / "options" / opt_folder
            layer_name = f"{base_name} - {opt_name}"
            layer_id = base64.urlsafe_b64encode(f"{layer_name}=={base_ver}".encode("utf-8")).decode("utf-8")
            opt_info = {
                "name": layer_name,
                "image": info_dict.get("image", ""),
                "url": info_dict.get("url", ""),
                "desc": f"Modular option: {opt_name}",
                "version": base_ver,
                "options": {},
                "depends": [],
                "showCompare": False,
                "showConvert": False,
                "id": layer_id,
                "platform": info_dict.get("platform", "wiiu"),
            }
            opt_bnp = layers_dir / f"{idx:02d}_opt.bnp"
            if _pack_dir_as_bnp(opt_dir, opt_bnp, opt_info, skip_options=False):
                layers.append((opt_name, opt_bnp))
                included_names.append(opt_name)

        return layers, included_names
    finally:
        staged.cleanup()


def convert_wiiu_bnp(source_bnp: Path, work_dir: Path) -> Path:
    """Convert a single Wii U BCML .bnp into a Switch .bnp using UBOTW-Converter."""
    work_dir.mkdir(parents=True, exist_ok=True)
    out_base = work_dir / "converted"
    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)  # Steam injects a 32-bit overlay that breaks subprocesses
    env["DOTNET_SYSTEM_GLOBALIZATION_INVARIANT"] = "1"
    proc = subprocess.run(
        [str(ubotw_launcher()), "-s", "-o", str(out_base), str(source_bnp)],
        cwd=str(work_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=UBOTW_TIMEOUT_SECONDS,
    )
    produced = sorted(work_dir.glob("*.bnp"))
    if proc.returncode != 0 or not produced:
        tail = "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-8:])
        raise RuntimeError(f"UBOTW-Converter failed (exit {proc.returncode}):\n{tail}")
    return produced[0]


def convert_wiiu_bnp_layers(
    source_bnp: Path,
    work_dir: Path,
    progress_cb: Callable[[int, str], None] | None = None,
) -> tuple[list[Path], list[str]]:
    """Sanitize a Wii U .bnp (stripping 0-byte dummy files & splitting modular default options)
    and convert every layer to Switch .bnp via UBOTW-Converter."""
    work_dir.mkdir(parents=True, exist_ok=True)
    layers, opt_names = prepare_wiiu_bnp_layers(source_bnp, work_dir)
    out_bnps: list[Path] = []
    total = len(layers)
    for idx, (label, layer_bnp) in enumerate(layers, 1):
        if progress_cb is not None:
            if total > 1:
                pct = 10 + int(((idx - 1) / total) * 45)
                progress_cb(pct, f"Converting .bnp module {idx}/{total} ({label}) via UBOTW-Converter…")
            else:
                progress_cb(-1, "Converting Wii U models, audio & Havok (UBOTW-Converter)…")
        sub_out = convert_wiiu_bnp(layer_bnp, work_dir / f"ubotw_{idx:02d}")
        out_bnps.append(sub_out)
    return out_bnps, opt_names


def merge_switch_bnps(switch_bnps: Sequence[Path], work_dir: Path) -> Path:
    """Install one or more Switch .bnp layers in BCML, merge ActorInfo/Bootup/Map/RSTB, and export as .7z."""
    work_dir.mkdir(parents=True, exist_ok=True)
    out_base = work_dir / "export"
    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    cmd = [str(bcml_python()), "-c", _BCML_MERGE_SCRIPT, str(out_base), *(str(p) for p in switch_bnps)]
    proc = subprocess.run(
        cmd,
        cwd=str(work_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=UBOTW_TIMEOUT_SECONDS,
    )
    produced = sorted(work_dir.glob("export*"))
    if proc.returncode != 0 or not produced:
        tail = "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-10:])
        raise RuntimeError(f"BCML merge/export failed (exit {proc.returncode}):\n{tail}")
    return produced[0]


def merge_switch_bnp(switch_bnp: Path, work_dir: Path) -> Path:
    """Install a Switch .bnp in BCML, merge ActorInfo/Bootup/Map/RSTB, and export as .7z."""
    return merge_switch_bnps([switch_bnp], work_dir)


def convert_wiiu_assets_in_tree(
    deployed_dir: Path,
    dump_root: Path | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> str:
    """Convert Wii U BFRES/BARS/BFLIM/Havok binaries in-place (including nested inside SARCs)."""
    import tempfile

    py = bcml_python()
    sp = py.parent.parent / "lib" / "python3.8" / "site-packages"
    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    env["DOTNET_SYSTEM_GLOBALIZATION_INVARIANT"] = "1"
    cmd = [str(py), "-c", _BATCH_ASSETS_SCRIPT, str(deployed_dir), str(sp), str(dump_root or "")]
    # Redirect stderr to a temp file (not PIPE) so large mods can never deadlock on a full 64 KB pipe buffer.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stderr_file:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            bufsize=1,
        )
        last_line = "BATCH_OK"
        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.strip()
            if not s:
                continue
            if s.startswith("PROGRESS "):
                parts = s.split()
                if len(parts) == 3 and progress_cb is not None:
                    try:
                        done, total = int(parts[1]), int(parts[2])
                        pct = 20 + int((done / max(1, total)) * 62)
                        progress_cb(pct, f"Converting models, audio, UI & physics ({done}/{total})…")
                    except ValueError:
                        pass
            elif s.startswith("BATCH_OK"):
                last_line = s
        ret = proc.wait(timeout=UBOTW_TIMEOUT_SECONDS)
        if ret != 0:
            stderr_file.seek(0)
            stderr_out = stderr_file.read()
            tail = "\n".join(stderr_out.strip().splitlines()[-10:])
            raise RuntimeError(f"Batch asset conversion failed:\n{tail}")
    return last_line


LANG_MIRROR_PAIRS: tuple[tuple[str, str], ...] = (
    ("EUen", "USen"),
    ("EUfr", "USfr"),
    ("EUes", "USes"),
)


def _mirror_ukmm_lang_entries(
    files_map: dict[str, bytes], manifest_text: str
) -> tuple[dict[str, bytes], str]:
    """Mirror EUen<->USen (and EUfr<->USfr, EUes<->USes) UKMM message packs so text shows in any region."""
    out_files = dict(files_map)
    out_manifest = manifest_text
    for a, b in LANG_MIRROR_PAIRS:
        for src_lang, dst_lang in ((a, b), (b, a)):
            src_msg = f"Message/Msg_{src_lang}.product.sarc"
            dst_msg = f"Message/Msg_{dst_lang}.product.sarc"
            if src_msg in out_files and dst_msg not in out_files:
                out_files[dst_msg] = out_files[src_msg]
            src_pack = f"Pack/Bootup_{src_lang}.pack"
            dst_pack = f"Pack/Bootup_{dst_lang}.pack"
            if src_pack in out_manifest and dst_pack not in out_manifest:
                out_manifest = out_manifest.replace(
                    src_pack, f"{src_pack}\n- {dst_pack}", 1
                )
    return out_files, out_manifest


def _extract_default_ukmm_options(meta_text: str) -> list[tuple[str, str]]:
    """Return [(option_name, option_rel_path)] for all default options listed in UKMM meta.yml."""
    import yaml

    clean_yaml = re.sub(r"![A-Za-z0-9_]+\s+", "", meta_text)
    try:
        meta = yaml.safe_load(clean_yaml) or {}
    except Exception:
        return []
    out: list[tuple[str, str]] = []
    for grp in meta.get("option_groups") or []:
        if not isinstance(grp, dict):
            continue
        defaults = set(grp.get("defaults") or [])
        for opt in grp.get("options") or []:
            if isinstance(opt, dict) and opt.get("name") in defaults and opt.get("path"):
                out.append((str(opt["name"]), str(opt["path"]).strip("/")))
    return out


def deploy_ukmm_mod_to_switch(
    source_path: Path,
    work_dir: Path,
    convert_wiiu_assets: bool = True,
    dump_root: Path | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> tuple[Path, str]:
    """Deploy a UKMM BotW mod (zip or staged folder, Wii U or Switch) onto Switch via isolated UKMM.

    Automatically mirrors regional English/French/Spanish message packs (EUen<->USen, etc.)
    and installs all UKMM default options as native UKMM merge layers.
    """
    ukmm = ukmm_binary()
    if ukmm is None:
        raise RuntimeError("ukmm binary not found.")

    if progress_cb:
        progress_cb(10, "Preparing UKMM package & default options…")
    work_dir.mkdir(parents=True, exist_ok=True)

    # Read all entries from zip or staged directory
    all_entries: dict[str, bytes] = {}
    if source_path.is_dir():
        for fp in sorted(source_path.rglob("*")):
            if fp.is_file():
                all_entries[fp.relative_to(source_path).as_posix()] = fp.read_bytes()
    else:
        with zipfile.ZipFile(source_path, "r") as zin:
            for item in zin.infolist():
                if not item.is_dir():
                    all_entries[item.filename] = zin.read(item.filename)

    raw_meta = all_entries.get("meta.yml", b"").decode("utf-8", errors="replace")
    default_options = _extract_default_ukmm_options(raw_meta)

    def _patch_meta(text: str) -> bytes:
        text = re.sub(r"^platform:.*$", "platform: Universal", text, flags=re.M)
        text = re.sub(r"^option_groups:\n(?:[ -].*\n)*", "option_groups: []\n", text, flags=re.M)
        text = re.sub(r"^masters:\n(?:[ ].*\n)*", "masters: {}\n", text, flags=re.M)
        return text.encode("utf-8")

    # Build base UKMM zip (without options/) with regional language mirroring
    base_files = {k: v for k, v in all_entries.items() if not k.startswith("options/")}
    base_manifest = base_files.get("manifest.yml", b"").decode("utf-8", errors="replace")
    base_files, base_manifest = _mirror_ukmm_lang_entries(base_files, base_manifest)
    base_files["manifest.yml"] = base_manifest.encode("utf-8")
    base_files["meta.yml"] = _patch_meta(raw_meta)

    patched_zip = work_dir / "ukmm_universal.zip"
    with zipfile.ZipFile(patched_zip, "w", compression=zipfile.ZIP_STORED) as zout:
        for rel, data in base_files.items():
            zout.writestr(rel, data)

    # Build standalone UKMM layer zips for each default option (e.g. Shrine Overhaul, Eventide Fix)
    option_zips: list[tuple[str, Path]] = []
    for idx, (opt_name, opt_path) in enumerate(default_options):
        prefix = f"options/{opt_path}/"
        opt_files = {
            k[len(prefix):]: v
            for k, v in all_entries.items()
            if k.startswith(prefix) and k != prefix
        }
        if "manifest.yml" not in opt_files:
            continue
        opt_manifest = opt_files["manifest.yml"].decode("utf-8", errors="replace")
        opt_files, opt_manifest = _mirror_ukmm_lang_entries(opt_files, opt_manifest)
        opt_files["manifest.yml"] = opt_manifest.encode("utf-8")
        safe_name = opt_name.replace('"', "'")
        opt_files["meta.yml"] = (
            "api: 0.17.0\n"
            f'name: "{safe_name}"\n'
            'version: "1.0.0"\n'
            'author: "UKMM Default Option"\n'
            'category: "Other"\n'
            'description: "Default UKMM option"\n'
            "platform: Universal\n"
            "url: ''\n"
            "option_groups: []\n"
            "masters: {}\n"
        ).encode("utf-8")
        opt_zip = work_dir / f"ukmm_opt_{idx}.zip"
        with zipfile.ZipFile(opt_zip, "w", compression=zipfile.ZIP_STORED) as zout:
            for rel, data in opt_files.items():
                zout.writestr(rel, data)
        option_zips.append((opt_name, opt_zip))

    cfg_dir = work_dir / "xdg_cfg" / "ukmm"
    storage_dir = work_dir / "storage"
    deploy_out = work_dir / "deployed"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    storage_dir.mkdir(parents=True, exist_ok=True)
    deploy_out.mkdir(parents=True, exist_ok=True)

    user_settings = (Path.home() / ".config" / "ukmm" / "settings.yml").read_text(encoding="utf-8")
    iso_settings = re.sub(r"^storage_dir:.*$", f"storage_dir: {storage_dir}", user_settings, flags=re.M)
    iso_settings = re.sub(r"^\s+output:.*$", f"    output: {deploy_out}", iso_settings, flags=re.M)
    iso_settings = re.sub(r"^current_mode:.*$", "current_mode: Switch", iso_settings, flags=re.M)
    (cfg_dir / "settings.yml").write_text(iso_settings, encoding="utf-8")

    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    env["XDG_CONFIG_HOME"] = str(work_dir / "xdg_cfg")

    if progress_cb:
        opt_note = f" + {len(option_zips)} default option(s)" if option_zips else ""
        progress_cb(-1, f"Merging & deploying UKMM mod{opt_note} onto Switch dump…")

    # Install base + any default option layers, then deploy once so UKMM merges everything cleanly
    install_queue: list[tuple[str, Path]] = [("base", patched_zip), *option_zips]
    for idx, (label, zpath) in enumerate(install_queue):
        is_last = idx == len(install_queue) - 1
        cmd = [str(ukmm), "-D", "install", str(zpath)] if is_last else [str(ukmm), "install", str(zpath)]
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=UBOTW_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            tail = "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-10:])
            raise RuntimeError(f"UKMM install failed for '{label}' (exit {proc.returncode}):\n{tail}")

    summary = "ukmm_deployed"
    if option_zips:
        summary += f" options={','.join(n for n, _ in option_zips)}"
    if convert_wiiu_assets and bcml_available():
        if progress_cb:
            progress_cb(20, "Converting models, audio, UI & physics…")
        batch_summary = convert_wiiu_assets_in_tree(
            deploy_out, dump_root=dump_root, progress_cb=progress_cb
        )
        summary = f"{batch_summary} ({summary})"
    return deploy_out, summary
