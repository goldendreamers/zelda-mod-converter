"""Switch BotW multi-mod merger (SARC, GameData, SaveDataFormat, Map, ActorInfo, BFRES, RSTB, Base + DLC).

Merges two or more converted Switch BotW mods (folders or .zip archives) into a single
unified Switch mod .zip so multiple mods — including major overhauls that share
Bootup.pack (gamedata.ssarc, savedataformat.ssarc, EventInfo.product.sbyml), TitleBG.pack,
AocMainField.pack, Map/MainField/*.smubin, ActorInfo.product.sbyml, and
ResourceSizeTable.product.srsizetable — can run together cleanly.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import struct
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import oead
import rstb

from .bfres_fix import repair_switch_bfres_tree
from .bfevfl_merge import is_bfevfl, merge_bfevfl_bytes
from .config import load_dumps_config
from .converter import (
    ConversionTarget,
    _bas_find_graph_issues,
    _detect_rstb_big_endian,
    _find_any_dump_root,
    _find_dump_root,
    _rebuild_botw_rstb,
    _repair_bas_bytes,
    _sanitize_switch_sarc,
    _upgrade_switch_actor_info,
)
from .emulators import detect_emulators, find_emulator_mod_dir
from .layout import repair_switch_bflyt_tev_modes
from .merge import _three_way_merge_array, three_way_merge
from .models import Game, Platform
from .msbt_merge import is_msbt, merge_msbt_bytes
from .unpacker import stage_mod
from .validator import validate_output_tree

BOTW_DLC_TID = "01007EF00011F001"
YAZ0_MAGIC = b"Yaz0"
SARC_MAGIC = b"SARC"
GAMEDATA_SHARD_LIMIT = 4096
SAVEDATA_SHARD_LIMIT = 8192
SARC_EXTS = {
    ".pack",
    ".sarc",
    ".ssarc",
    ".sbactorpack",
    ".sbeventpack",
    ".sblarc",
    ".sbfarc",
    ".sbitemico",
}
_BGDATA_SHARD_RE = re.compile(r"^(.+)_(\d+)\.bgdata$", re.IGNORECASE)


@dataclass(slots=True)
class MergeResult:
    output_zip_path: Path
    merged_mods: list[str]
    total_files: int
    merged_sarcs: int = 0
    merged_actorinfo_count: int = 0
    merged_rstb_entries: int = 0
    repaired_bfres_files: int = 0
    has_dlc: bool = False
    warnings: list[str] = field(default_factory=list)
    validation_passed: bool = True
    validation_issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_zip_path": str(self.output_zip_path),
            "merged_mods": self.merged_mods,
            "total_files": self.total_files,
            "merged_sarcs": self.merged_sarcs,
            "merged_actorinfo_count": self.merged_actorinfo_count,
            "merged_rstb_entries": self.merged_rstb_entries,
            "repaired_bfres_files": self.repaired_bfres_files,
            "has_dlc": self.has_dlc,
            "warnings": self.warnings,
            "validation_passed": self.validation_passed,
            "validation_issues": self.validation_issues,
        }


def _unwrap_yaz0(data: bytes) -> tuple[bytes, bool]:
    if data[:4] == YAZ0_MAGIC:
        return bytes(oead.yaz0.decompress(data)), True
    return data, False


def _wrap_yaz0(data: bytes, was_yaz0: bool) -> bytes:
    return bytes(oead.yaz0.compress(data)) if was_yaz0 else data


def _is_byml(data: bytes) -> bool:
    return len(data) >= 2 and data[:2] in (b"YB", b"BY")


def _is_aamp(data: bytes) -> bool:
    return len(data) >= 4 and data[:4] == b"AAMP"


def _is_blal(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"BLAL"


def _parse_blal(data: bytes) -> set[int] | None:
    if not _is_blal(data):
        return None
    bom = data[4:6]
    endian = "<" if bom == b"\xff\xfe" else (">" if bom == b"\xfe\xff" else None)
    if endian is None:
        return None
    _ver, count = struct.unpack_from(f"{endian}HI", data, 6)
    if len(data) < 12 + count * 4:
        return None
    return set(struct.unpack_from(f"{endian}{count}I", data, 12))


def _merge_blal_bytes(mod_blobs: Sequence[bytes], vanilla_blob: bytes | None) -> bytes:
    """3-way merge Switch Sound/LoopAssetList.blal sorted CRC32 hash tables."""
    van_set = _parse_blal(vanilla_blob) if vanilla_blob is not None else None
    mod_sets = [s for b in mod_blobs if (s := _parse_blal(b)) is not None]
    if not mod_sets:
        return mod_blobs[-1]
    merged: set[int] = set(van_set) if van_set is not None else set(mod_sets[0])
    for ms in mod_sets if van_set is not None else mod_sets[1:]:
        if van_set is not None:
            # Explicit deletions relative to vanilla
            for h in van_set - ms:
                merged.discard(h)
            # Additions relative to vanilla
            merged.update(ms - van_set)
        else:
            merged.update(ms)
    ordered = sorted(merged)
    return struct.pack("<4sHHI", b"BLAL", 0xFEFF, 1, len(ordered)) + (
        struct.pack(f"<{len(ordered)}I", *ordered) if ordered else b""
    )


def _semantically_equal_to_vanilla(mod_raw: bytes, van_raw: bytes) -> bool:
    """Return True if mod_raw is identical to van_raw after Yaz0 decompression or BYML/AAMP parsing."""
    if mod_raw == van_raw:
        return True
    m_dec, _ = _unwrap_yaz0(mod_raw)
    v_dec, _ = _unwrap_yaz0(van_raw)
    if m_dec == v_dec:
        return True
    if _is_byml(m_dec) and _is_byml(v_dec):
        try:
            return bool(oead.byml.from_binary(m_dec) == oead.byml.from_binary(v_dec))
        except Exception:
            return False
    if _is_aamp(m_dec) and _is_aamp(v_dec):
        try:
            return bool(oead.aamp.ParameterIO.from_binary(m_dec) == oead.aamp.ParameterIO.from_binary(v_dec))
        except Exception:
            return False
    return False


def _merge_aamp_list(
    dst: oead.aamp.ParameterList,
    van: oead.aamp.ParameterList | None,
    mod: oead.aamp.ParameterList,
) -> None:
    """Apply differences (additions, modifications, and deletions) from van->mod onto dst recursively."""
    if van is not None:
        for obj_name in list(van.objects.keys()):
            if obj_name not in mod.objects and obj_name in dst.objects and dst.objects[obj_name] == van.objects[obj_name]:
                del dst.objects[obj_name]
        for list_name in list(van.lists.keys()):
            if list_name not in mod.lists and list_name in dst.lists and dst.lists[list_name] == van.lists[list_name]:
                del dst.lists[list_name]

    for obj_name, mod_obj in mod.objects.items():
        van_obj = van.objects[obj_name] if (van is not None and obj_name in van.objects) else None
        if van_obj is None:
            dst.objects[obj_name] = mod_obj
        else:
            dst_obj = dst.objects[obj_name] if obj_name in dst.objects else oead.aamp.ParameterObject()
            for p_name in list(van_obj.params.keys()):
                if p_name not in mod_obj.params and p_name in dst_obj.params and dst_obj.params[p_name] == van_obj.params[p_name]:
                    del dst_obj.params[p_name]
            for p_name, mod_p in mod_obj.params.items():
                if p_name not in van_obj.params or mod_p != van_obj.params[p_name]:
                    dst_obj.params[p_name] = mod_p
            dst.objects[obj_name] = dst_obj

    for list_name, mod_sub in mod.lists.items():
        van_sub = van.lists[list_name] if (van is not None and list_name in van.lists) else None
        if van_sub is None:
            dst.lists[list_name] = mod_sub
        else:
            dst_sub = dst.lists[list_name] if list_name in dst.lists else oead.aamp.ParameterList()
            _merge_aamp_list(dst_sub, van_sub, mod_sub)
            dst.lists[list_name] = dst_sub


def _bas_topology_signature(pio: oead.aamp.ParameterIO) -> tuple[int, tuple[tuple[int, ...], ...]] | None:
    elems = pio.lists.get("Elements")
    if elems is None:
        return None
    n = len(elems.lists)
    edges: list[tuple[int, ...]] = []
    for i in range(n):
        el = elems.lists.get(f"Element{i}")
        if el is None:
            return None
        ch = el.objects.get("Children")
        kids = tuple(int(p.v) for p in ch.params.values() if isinstance(p.v, int) and not isinstance(p.v, bool)) if ch else ()
        edges.append(kids)
    return (n, tuple(edges))


def _baiprog_topology_signature(pio: oead.aamp.ParameterIO) -> tuple[int, int, tuple[tuple[int, ...], ...]] | None:
    ai_list = pio.lists.get("AI")
    if ai_list is None:
        return None
    act_list = pio.lists.get("Action")
    n_ai = len(ai_list.lists)
    n_act = len(act_list.lists) if act_list is not None else 0
    edges: list[tuple[int, ...]] = []
    for i in range(n_ai):
        node = ai_list.lists.get(f"AI_{i}")
        if node is None:
            return None
        ch = node.objects.get("ChildIdx")
        kids = tuple(int(p.v) for p in ch.params.values() if isinstance(p.v, int) and not isinstance(p.v, bool)) if ch else ()
        edges.append(kids)
    return (n_ai, n_act, tuple(edges))


def _merge_aamp_bytes(
    mod_blobs: Sequence[bytes],
    vanilla_blob: bytes | None,
    inner_name: str = "",
) -> bytes:
    """3-way merge multiple AAMP files while protecting index-addressed .bas / .baiprog graphs."""
    was_yaz0 = any(b[:4] == YAZ0_MAGIC for b in mod_blobs) or (
        vanilla_blob is not None and vanilla_blob[:4] == YAZ0_MAGIC
    )
    van_pio = None
    if vanilla_blob is not None:
        v_dec, _ = _unwrap_yaz0(vanilla_blob)
        if _is_aamp(v_dec):
            try:
                van_pio = oead.aamp.ParameterIO.from_binary(v_dec)
            except Exception:
                van_pio = None

    parsed: list[tuple[bytes, oead.aamp.ParameterIO]] = []
    for blob in mod_blobs:
        dec, _ = _unwrap_yaz0(blob)
        if _is_aamp(dec):
            try:
                parsed.append((blob, oead.aamp.ParameterIO.from_binary(dec)))
            except Exception:
                pass
    if not parsed:
        return mod_blobs[-1]

    # Filter out unmodified vanilla copies so a single mod's deletions/rewrites survive verbatim
    if van_pio is not None:
        changed = [(b, p) for b, p in parsed if p != van_pio]
        if not changed:
            return vanilla_blob  # type: ignore[return-value]
    else:
        changed = parsed

    low_name = inner_name.lower()
    is_bas = low_name.endswith((".bas", ".sbas")) or any("Elements" in p.lists for _, p in changed)
    is_baiprog = low_name.endswith((".baiprog", ".sbaiprog")) or any(
        "AI" in p.lists and "Action" in p.lists for _, p in changed
    )

    if len(changed) == 1:
        out_b = changed[0][0]
        if is_bas:
            out_b, _, _ = _repair_bas_bytes(out_b, vanilla_blob)
        return out_b

    # Index-addressed graph AAMPs (.bas / .baiprog): NEVER key-merge across mismatched node tables,
    # because Element0..N / AI_0..N array indices collide and create infinite-recursion cycles!
    if is_bas:
        van_sig = _bas_topology_signature(van_pio) if van_pio is not None else None
        same_topo = van_sig is not None and all(_bas_topology_signature(p) == van_sig for _, p in changed)
        if not same_topo:
            for cand_blob, _ in reversed(changed):
                repaired, _, _ = _repair_bas_bytes(cand_blob, None)
                try:
                    rep_dec, _ = _unwrap_yaz0(repaired)
                    if not _bas_find_graph_issues(oead.aamp.ParameterIO.from_binary(rep_dec)):
                        return repaired
                except Exception:
                    continue
            return vanilla_blob if vanilla_blob is not None else changed[-1][0]

    if is_baiprog:
        van_sig_ai = _baiprog_topology_signature(van_pio) if van_pio is not None else None
        same_ai_topo = van_sig_ai is not None and all(
            _baiprog_topology_signature(p) == van_sig_ai for _, p in changed
        )
        if not same_ai_topo:
            return changed[-1][0]

    pios = [p for _, p in changed]
    if van_pio is not None:
        merged = oead.aamp.ParameterIO.from_binary(bytes(van_pio.to_binary()))
        for mod_pio in pios:
            _merge_aamp_list(merged, van_pio, mod_pio)
    else:
        merged = oead.aamp.ParameterIO.from_binary(bytes(pios[0].to_binary()))
        for mod_pio in pios[1:]:
            _merge_aamp_list(merged, None, mod_pio)

    out_bytes = _wrap_yaz0(bytes(merged.to_binary()), was_yaz0)
    if is_bas:
        out_bytes, _, _ = _repair_bas_bytes(out_bytes, vanilla_blob)
    return out_bytes


def _merge_actorinfo_bytes(
    mod_blobs: Sequence[bytes],
    vanilla_blob: bytes | None,
) -> tuple[bytes, int]:
    """Merge multiple Switch ActorInfo.product.sbyml files, diffing against vanilla when available."""
    van_actors: dict[str, Any] = {}
    if vanilla_blob is not None:
        v_dec, _ = _unwrap_yaz0(vanilla_blob)
        v_doc = oead.byml.from_binary(v_dec)
        for a in v_doc.get("Actors", []):
            van_actors[str(a["name"])] = a

    merged_actors: dict[str, Any] = dict(van_actors)
    changed_count = 0

    for blob in mod_blobs:
        dec, _ = _unwrap_yaz0(blob)
        doc = oead.byml.from_binary(dec)
        for a in doc.get("Actors", []):
            name = str(a["name"])
            if not van_actors:
                merged_actors[name] = a
                changed_count += 1
            elif name not in van_actors or a != van_actors[name]:
                if name in van_actors and "instSize" in a and "instSize" in van_actors[name]:
                    van_sz = int(van_actors[name]["instSize"])
                    if int(a["instSize"]) < van_sz:
                        a = oead.byml.Hash(dict(a.items()))
                        a["instSize"] = oead.S32(van_sz)
                merged_actors[name] = a
                changed_count += 1

    # BotW requires Hashes (U32 CRC32) sorted ascending with Actors in matching order
    entries = sorted(
        ((zlib.crc32(name.encode("utf-8")) & 0xFFFFFFFF, actor) for name, actor in merged_actors.items()),
        key=lambda x: x[0],
    )
    out_doc = oead.byml.Hash(
        {
            "Actors": oead.byml.Array([a for _, a in entries]),
            "Hashes": oead.byml.Array([oead.U32(h) for h, _ in entries]),
        }
    )
    out_bin = bytes(oead.byml.to_binary(out_doc, False, 2))
    return bytes(oead.yaz0.compress(out_bin)), changed_count


def _parse_gamedata_pool(
    sarc_blob: bytes,
) -> tuple[dict[str, dict[Any, Any]], dict[str, str]]:
    """Extract all flags from a gamedata.ssarc grouped by normalized shard prefix.

    Returns:
      pools: {prefix: {flag_key: flag_Hash}}
      root_keys: {prefix: byml_root_array_key}
    """
    dec, _ = _unwrap_yaz0(sarc_blob)
    if dec[:4] != SARC_MAGIC:
        return {}, {}
    s = oead.Sarc(dec)
    pools: dict[str, dict[Any, Any]] = {}
    root_keys: dict[str, str] = {}
    for f in sorted(s.get_files(), key=lambda x: x.name):
        clean_name = f.name.lstrip("/")
        m = _BGDATA_SHARD_RE.match(clean_name)
        if not m:
            continue
        prefix = m.group(1)
        # Normalize UKMM/BCML aliases so cross-tool mods never duplicate flags:
        # - BCML 3.x merges revival_bool_data into bool_data and revival_s32_data into s32_data
        # - Some tools emit string_data instead of vanilla string32_data
        if prefix.startswith("revival_"):
            prefix = prefix[len("revival_") :]
        if prefix == "string_data":
            prefix = "string32_data"
        fdec, _ = _unwrap_yaz0(bytes(f.data))
        if not _is_byml(fdec):
            continue
        doc = oead.byml.from_binary(fdec)
        if not isinstance(doc, oead.byml.Hash):
            continue
        for k, arr in doc.items():
            if not isinstance(arr, oead.byml.Array):
                continue
            root_keys.setdefault(prefix, str(k))
            bucket = pools.setdefault(prefix, {})
            for item in arr:
                if not isinstance(item, oead.byml.Hash):
                    continue
                if "DataName" in item:
                    fkey: Any = str(item["DataName"])
                elif "HashValue" in item:
                    fkey = int(item["HashValue"])
                else:
                    continue
                bucket[fkey] = item
    return pools, root_keys


def _merge_gamedata_sarc(
    mod_blobs: Sequence[bytes],
    vanilla_blob: bytes | None,
) -> tuple[bytes, dict[str, int]]:
    """Globally merge GameData/gamedata.ssarc across all shards, deduplicate, and re-shard <= 4096/file.

    Returns (yaz0_sarc_bytes, save_flags_map {DataName: signed_S32_HashValue} for IsSave=True flags).
    """
    was_yaz0 = any(b[:4] == YAZ0_MAGIC for b in mod_blobs) or (
        vanilla_blob is not None and vanilla_blob[:4] == YAZ0_MAGIC
    )
    van_pools: dict[str, dict[Any, Any]] = {}
    root_keys: dict[str, str] = {}
    if vanilla_blob is not None:
        van_pools, root_keys = _parse_gamedata_pool(vanilla_blob)

    merged_pools: dict[str, dict[Any, Any]] = {
        prefix: dict(bucket) for prefix, bucket in van_pools.items()
    }
    deleted_van: dict[str, set[Any]] = {}
    modified_van: dict[str, set[Any]] = {}

    for blob in mod_blobs:
        mod_pools, mod_rkeys = _parse_gamedata_pool(blob)
        for prefix, rkey in mod_rkeys.items():
            root_keys.setdefault(prefix, rkey)
        for prefix, mod_bucket in mod_pools.items():
            van_bucket = van_pools.get(prefix, {})
            dst_bucket = merged_pools.setdefault(prefix, {})
            # If a full-table mod intentionally pruned unused vanilla flags (e.g. Second Wind / Relics
            # trimming vanilla flags to stay under BotW's 1 MiB game_data.sav write limit), honor those
            # deletions unless another mod explicitly modified that vanilla flag.
            if van_bucket and len(mod_bucket) >= len(van_bucket) // 2:
                pruned = van_bucket.keys() - mod_bucket.keys()
                if pruned:
                    deleted_van.setdefault(prefix, set()).update(pruned)
            for fkey, item in mod_bucket.items():
                if not van_pools or fkey not in van_bucket or item != van_bucket[fkey]:
                    dst_bucket[fkey] = item
                    if fkey in van_bucket:
                        modified_van.setdefault(prefix, set()).add(fkey)

    for prefix, pruned_keys in deleted_van.items():
        keep_keys = modified_van.get(prefix, set())
        dst_bucket = merged_pools.get(prefix)
        if dst_bucket:
            for fkey in pruned_keys - keep_keys:
                dst_bucket.pop(fkey, None)

    # BotW Switch 1.5.0 SaveMgr hangs if serialized game_data.sav exceeds 1 MiB (1,048,576 B).
    # If a large multi-mod merge exceeds the safe 1,036,000 B budget, flip IsSave=False on
    # disposable vanilla overworld respawnables (barrels, crates, wild animals, respawning herbs)
    # until the serialized save size fits safely under 1 MiB. Never touches quests, chests, or mod flags.
    _SAVE_BUDGET_BYTES = 1_036_000
    _DISPOSABLE_SAVE_PREFIXES = (
        "MainField_PartsDrop_",
        "MainField_Barrel_",
        "MainField_Kibako_",
        "MainField_Animal_",
        "MainField_Item_",
    )

    def _entry_save_bytes(cat: str, item: Any) -> int:
        iv = item.get("InitValue")
        n = (
            len(iv[0]["Values"])
            if (isinstance(iv, oead.byml.Array) and len(iv) and isinstance(iv[0], oead.byml.Hash) and "Values" in iv[0])
            else 1
        )
        if "string256" in cat:
            return n * 512
        if "string64" in cat:
            return n * 128
        if "string" in cat:
            return n * 64
        if "vector4f" in cat:
            return n * 32
        if "vector3f" in cat:
            return n * 24
        if "vector2f" in cat:
            return n * 16
        return n * 8

    est_save_bytes = 12
    for prefix, bucket in merged_pools.items():
        for item in bucket.values():
            if isinstance(item, oead.byml.Hash) and item.get("IsSave"):
                est_save_bytes += _entry_save_bytes(prefix, item)

    if est_save_bytes > _SAVE_BUDGET_BYTES:
        for disp_pref in _DISPOSABLE_SAVE_PREFIXES:
            if est_save_bytes <= _SAVE_BUDGET_BYTES:
                break
            for prefix in ("bool_data", "s32_data"):
                bucket = merged_pools.get(prefix)
                if not bucket:
                    continue
                for fkey, item in list(bucket.items()):
                    if est_save_bytes <= _SAVE_BUDGET_BYTES:
                        break
                    if (
                        isinstance(item, oead.byml.Hash)
                        and item.get("IsSave")
                        and str(item.get("DataName", "")).startswith(disp_pref)
                    ):
                        new_item = oead.byml.Hash(dict(item.items()))
                        new_item["IsSave"] = False
                        bucket[fkey] = new_item
                        est_save_bytes -= 8

    # Collect IsSave=True flags so savedataformat.ssarc stays in sync
    save_flags: dict[str, int] = {}
    writer = oead.SarcWriter(endian=oead.Endianness.Little)
    for prefix, bucket in sorted(merged_pools.items()):
        rkey = root_keys.get(prefix, prefix)
        items = list(bucket.values())
        for item in items:
            if isinstance(item, oead.byml.Hash) and item.get("IsSave") and "DataName" in item and "HashValue" in item:
                save_flags[str(item["DataName"])] = int(item["HashValue"])
        # Re-shard into chunks of <= GAMEDATA_SHARD_LIMIT (4096) with leading '/' like vanilla
        if not items:
            continue
        for shard_idx in range(0, len(items), GAMEDATA_SHARD_LIMIT):
            chunk = items[shard_idx : shard_idx + GAMEDATA_SHARD_LIMIT]
            out_doc = oead.byml.Hash({rkey: oead.byml.Array(chunk)})
            out_bin = bytes(oead.byml.to_binary(out_doc, False, 2))
            writer.files[f"/{prefix}_{shard_idx // GAMEDATA_SHARD_LIMIT}.bgdata"] = out_bin

    _, out_sarc = writer.write()
    return _wrap_yaz0(bytes(out_sarc), was_yaz0), save_flags


def _parse_savedataformat_pool(
    sarc_blob: bytes,
) -> tuple[list[str], dict[str, Any], dict[str, dict[str, Any]], Any]:
    """Parse savedataformat.ssarc into per-file_name pools.

    Returns (file_order, file_headers, pools {file_name: {DataName: entry_Hash}}, save_info).
    """
    dec, _ = _unwrap_yaz0(sarc_blob)
    if dec[:4] != SARC_MAGIC:
        return [], {}, {}, None
    s = oead.Sarc(dec)
    file_order: list[str] = []
    file_headers: dict[str, Any] = {}
    pools: dict[str, dict[str, Any]] = {}
    save_info = None

    def _sort_key(sf: Any) -> tuple[int, str]:
        m = re.search(r"(\d+)", sf.name)
        return (int(m.group(1)) if m else 9999, sf.name)

    for sf in sorted(s.get_files(), key=_sort_key):
        fdec, _ = _unwrap_yaz0(bytes(sf.data))
        if not _is_byml(fdec):
            continue
        doc = oead.byml.from_binary(fdec)
        if not isinstance(doc, oead.byml.Hash):
            continue
        if save_info is None and "save_info" in doc:
            save_info = doc["save_info"]
        fl = doc.get("file_list")
        if not isinstance(fl, oead.byml.Array) or len(fl) < 2:
            continue
        hdr = fl[0]
        arr = fl[1]
        if not isinstance(hdr, oead.byml.Hash) or not isinstance(arr, oead.byml.Array):
            continue
        fname = str(hdr.get("file_name", "game_data.sav"))
        if fname not in file_headers:
            file_order.append(fname)
            file_headers[fname] = hdr
        bucket = pools.setdefault(fname, {})
        for entry in arr:
            if isinstance(entry, oead.byml.Hash) and "DataName" in entry and "HashValue" in entry:
                bucket[str(entry["DataName"])] = entry
    return file_order, file_headers, pools, save_info


def _merge_savedataformat_sarc(
    mod_blobs: Sequence[bytes],
    vanilla_blob: bytes | None,
    extra_save_flags: dict[str, int] | None = None,
) -> bytes:
    """Globally merge GameData/savedataformat.ssarc, sort by S32 HashValue, and re-shard <= 8192/file."""
    was_yaz0 = any(b[:4] == YAZ0_MAGIC for b in mod_blobs) or (
        vanilla_blob is not None and vanilla_blob[:4] == YAZ0_MAGIC
    )
    file_order: list[str] = []
    file_headers: dict[str, Any] = {}
    van_pools: dict[str, dict[str, Any]] = {}
    save_info = None

    if vanilla_blob is not None:
        file_order, file_headers, van_pools, save_info = _parse_savedataformat_pool(vanilla_blob)

    merged_pools: dict[str, dict[str, Any]] = {
        fname: dict(bucket) for fname, bucket in van_pools.items()
    }

    for blob in mod_blobs:
        m_order, m_headers, m_pools, m_sinfo = _parse_savedataformat_pool(blob)
        if save_info is None and m_sinfo is not None:
            save_info = m_sinfo
        for fname in m_order:
            if fname not in file_headers:
                file_order.append(fname)
                file_headers[fname] = m_headers[fname]
        for fname, mod_bucket in m_pools.items():
            van_bucket = van_pools.get(fname, {})
            dst_bucket = merged_pools.setdefault(fname, {})
            for dname, entry in mod_bucket.items():
                if not van_pools or dname not in van_bucket or entry != van_bucket[dname]:
                    dst_bucket[dname] = entry

    # Sync game_data.sav with merged gamedata.ssarc IsSave=True flags:
    # 1) Add any missing IsSave=True flags (unless already in caption.sav / option.sav)
    # 2) Prune flags that were deleted from gamedata.ssarc so game_data.sav stays under BotW's 1 MiB limit
    if extra_save_flags and "game_data.sav" in merged_pools:
        other_saved = set()
        for fn, bucket in merged_pools.items():
            if fn != "game_data.sav":
                other_saved.update(bucket.keys())
        gd_bucket = merged_pools["game_data.sav"]
        for dname in list(gd_bucket.keys()):
            if dname not in extra_save_flags:
                gd_bucket.pop(dname, None)
        for dname, hval in extra_save_flags.items():
            if dname not in gd_bucket and dname not in other_saved:
                gd_bucket[dname] = oead.byml.Hash({"DataName": dname, "HashValue": oead.S32(hval)})

    writer = oead.SarcWriter(endian=oead.Endianness.Little)
    shard_num = 0
    for fname in file_order:
        hdr = file_headers[fname]
        entries = list(merged_pools.get(fname, {}).values())
        # BotW expects saveformat entries sorted ascending by signed S32 HashValue
        entries.sort(key=lambda e: int(e["HashValue"]))
        for start in range(0, max(1, len(entries)), SAVEDATA_SHARD_LIMIT):
            chunk = entries[start : start + SAVEDATA_SHARD_LIMIT]
            out_doc = oead.byml.Hash(
                {
                    "file_list": oead.byml.Array([hdr, oead.byml.Array(chunk)]),
                    "save_info": save_info
                    if save_info is not None
                    else oead.byml.Array(
                        [
                            oead.byml.Hash(
                                {
                                    "directory_num": oead.S32(8),
                                    "is_build_machine": True,
                                    "revision": oead.S32(18203),
                                }
                            )
                        ]
                    ),
                }
            )
            out_bin = bytes(oead.byml.to_binary(out_doc, False, 2))
            writer.files[f"/saveformat_{shard_num}.bgsvdata"] = out_bin
            shard_num += 1

    _, out_sarc = writer.write()
    return _wrap_yaz0(bytes(out_sarc), was_yaz0)


def _remap_mubin_obj_hashids(obj: Any, remap: dict[int, int]) -> Any:
    """Return a copy of a BYML map Obj/Rail Hash with HashId and LinksToObj/LinksToRail remapped."""
    if not isinstance(obj, oead.byml.Hash):
        return obj
    new_h = oead.byml.Hash(dict(obj.items()))
    if "HashId" in new_h and int(new_h["HashId"]) in remap:
        new_h["HashId"] = oead.U32(remap[int(new_h["HashId"])])
    for link_key in ("LinksToObj", "LinksToRail"):
        if link_key in new_h and isinstance(new_h[link_key], oead.byml.Array):
            new_links = []
            changed_link = False
            for lnk in new_h[link_key]:
                if isinstance(lnk, oead.byml.Hash) and "DestUnitHashId" in lnk and int(lnk["DestUnitHashId"]) in remap:
                    nl = oead.byml.Hash(dict(lnk.items()))
                    nl["DestUnitHashId"] = oead.U32(remap[int(lnk["DestUnitHashId"])])
                    new_links.append(nl)
                    changed_link = True
                else:
                    new_links.append(lnk)
            if changed_link:
                new_h[link_key] = oead.byml.Array(new_links)
    return new_h


def _is_distinct_custom_mubin_obj(existing: Any, incoming: Any) -> bool:
    """Return True when two mods independently created unrelated custom Objs/Rails with the same HashId."""
    if not isinstance(existing, oead.byml.Hash) or not isinstance(incoming, oead.byml.Hash):
        return False
    if existing == incoming:
        return False
    u1 = str(existing.get("UnitConfigName", ""))
    u2 = str(incoming.get("UnitConfigName", ""))
    if u1 and u2 and u1 != u2:
        return True
    t1 = existing.get("Translate")
    t2 = incoming.get("Translate")
    if (
        isinstance(t1, oead.byml.Array)
        and isinstance(t2, oead.byml.Array)
        and len(t1) == 3
        and len(t2) == 3
    ):
        dist_sq = sum((float(t1[i]) - float(t2[i])) ** 2 for i in range(3))
        if dist_sq > 25.0:  # > 5 m apart -> clearly two distinct custom placements
            return True
    return False


def _merge_byml_bytes(mod_blobs: Sequence[bytes], vanilla_blob: bytes | None, inner_name: str = "") -> bytes:
    """Deep-merge multiple Switch BYML files (EventInfo, Map .smubin, generic Hash BYMLs)."""
    was_yaz0 = any(b[:4] == YAZ0_MAGIC for b in mod_blobs) or (
        vanilla_blob is not None and vanilla_blob[:4] == YAZ0_MAGIC
    )
    van_doc = None
    if vanilla_blob is not None:
        v_dec, _ = _unwrap_yaz0(vanilla_blob)
        if _is_byml(v_dec):
            van_doc = oead.byml.from_binary(v_dec)

    docs = []
    for blob in mod_blobs:
        dec, _ = _unwrap_yaz0(blob)
        if _is_byml(dec):
            docs.append(oead.byml.from_binary(dec))
    if not docs:
        return mod_blobs[-1]

    # Map unit BYMLs (.smubin / .mubin containing Objs or Rails): merge Objs and Rails arrays by HashId,
    # automatically remapping colliding non-vanilla custom HashIds across unrelated mods (preserving links).
    # Global static map BYMLs (Map/MainField/Static.smubin, Map/CDungeon/Static.smubin, Location.smubin)
    # do NOT contain Objs/Rails and fall through to structural 3-way Hash/Array merging below!
    has_map_unit_keys = (
        isinstance(van_doc, oead.byml.Hash) and ("Objs" in van_doc or "Rails" in van_doc)
    ) or any(isinstance(d, oead.byml.Hash) and ("Objs" in d or "Rails" in d) for d in docs)
    if inner_name.lower().endswith((".smubin", ".mubin")) and isinstance(docs[0], oead.byml.Hash) and has_map_unit_keys:
        base_doc = van_doc if isinstance(van_doc, oead.byml.Hash) else docs[0]
        merged = oead.byml.Hash(dict(base_doc.items()))
        van_maps: dict[str, dict[int, Any]] = {}
        cur_maps: dict[str, dict[int, Any]] = {}
        used_ids: set[int] = set()
        for arr_key in ("Objs", "Rails"):
            van_arr = base_doc[arr_key] if (arr_key in base_doc and isinstance(base_doc[arr_key], oead.byml.Array)) else []
            v_by_id: dict[int, Any] = {}
            for obj in van_arr:
                if isinstance(obj, oead.byml.Hash) and "HashId" in obj:
                    hid = int(obj["HashId"])
                    v_by_id[hid] = obj
                    used_ids.add(hid)
            van_maps[arr_key] = v_by_id
            cur_maps[arr_key] = dict(v_by_id)

        next_custom_id = 0xFEFF0000
        for d in docs:
            if not isinstance(d, oead.byml.Hash):
                continue
            mod_maps: dict[str, dict[int, Any]] = {}
            for arr_key in ("Objs", "Rails"):
                m_by_id: dict[int, Any] = {}
                if arr_key in d and isinstance(d[arr_key], oead.byml.Array):
                    for obj in d[arr_key]:
                        if isinstance(obj, oead.byml.Hash) and "HashId" in obj:
                            m_by_id[int(obj["HashId"])] = obj
                mod_maps[arr_key] = m_by_id

            # Detect colliding brand-new custom HashIds across both Objs and Rails for this mod
            remap: dict[int, int] = {}
            for arr_key in ("Objs", "Rails"):
                v_by_id = van_maps[arr_key]
                c_by_id = cur_maps[arr_key]
                for hid, obj in mod_maps[arr_key].items():
                    if v_by_id and hid not in v_by_id and hid in c_by_id and _is_distinct_custom_mubin_obj(c_by_id[hid], obj):
                        while next_custom_id in used_ids or next_custom_id in mod_maps["Objs"] or next_custom_id in mod_maps["Rails"]:
                            next_custom_id = (next_custom_id - 1) & 0xFFFFFFFF
                            if next_custom_id == 0:
                                next_custom_id = 0xFEFF0000
                        remap[hid] = next_custom_id
                        used_ids.add(next_custom_id)
                        next_custom_id = (next_custom_id - 1) & 0xFFFFFFFF

            for arr_key in ("Objs", "Rails"):
                v_by_id = van_maps[arr_key]
                c_by_id = cur_maps[arr_key]
                m_by_id = mod_maps[arr_key]
                if not m_by_id and arr_key not in d:
                    continue
                for hid, obj in m_by_id.items():
                    if not v_by_id or hid not in v_by_id or obj != v_by_id[hid]:
                        eff_obj = _remap_mubin_obj_hashids(obj, remap) if remap else obj
                        eff_hid = remap.get(hid, hid)
                        c_by_id[eff_hid] = eff_obj
                        used_ids.add(eff_hid)
                if v_by_id:
                    for hid in list(v_by_id.keys()):
                        if hid not in m_by_id and hid in c_by_id and c_by_id[hid] == v_by_id[hid]:
                            del c_by_id[hid]

        for arr_key in ("Objs", "Rails"):
            if cur_maps[arr_key] or arr_key in merged:
                merged[arr_key] = oead.byml.Array(list(cur_maps[arr_key].values()))
        out_bin = bytes(oead.byml.to_binary(merged, False, 2))
        return _wrap_yaz0(out_bin, was_yaz0)

    # EventInfo.product.sbyml: union subfile/child/bgm/camera arrays across mods so shared
    # resident events (e.g. Demo025_0<Demo025_0>) keep every mod's subfiles & children.
    if inner_name.lower().endswith("eventinfo.product.sbyml") and isinstance(docs[0], oead.byml.Hash):
        cur = oead.byml.Hash(dict(van_doc.items())) if isinstance(van_doc, oead.byml.Hash) else oead.byml.Hash(dict(docs[0].items()))
        van_hash = van_doc if isinstance(van_doc, oead.byml.Hash) else None
        for d in docs:
            if not isinstance(d, oead.byml.Hash):
                continue
            for ev_key, ev_val in d.items():
                if van_hash is not None and ev_key in van_hash and ev_val == van_hash[ev_key]:
                    continue
                if ev_key in cur and isinstance(cur[ev_key], oead.byml.Hash) and isinstance(ev_val, oead.byml.Hash):
                    van_ev = van_hash[ev_key] if (van_hash is not None and ev_key in van_hash and isinstance(van_hash[ev_key], oead.byml.Hash)) else None
                    merged_ev = oead.byml.Hash(dict(cur[ev_key].items()))
                    for fk, fv in ev_val.items():
                        if van_ev is not None and fk in van_ev and fv == van_ev[fk]:
                            continue
                        if fk in ("subfile", "child", "bgm", "camera") and isinstance(fv, oead.byml.Array) and fk in merged_ev and isinstance(merged_ev[fk], oead.byml.Array):
                            combined = list(merged_ev[fk])
                            for item in fv:
                                if item not in combined:
                                    combined.append(item)
                            merged_ev[fk] = oead.byml.Array(combined)
                        else:
                            merged_ev[fk] = fv
                    cur[ev_key] = merged_ev
                else:
                    cur[ev_key] = ev_val
        out_bin = bytes(oead.byml.to_binary(cur, False, 2))
        return _wrap_yaz0(out_bin, was_yaz0)

    # Generic Hash BYML: 3-way merge onto vanilla
    if van_doc is not None:
        cur = van_doc
        for d in docs:
            cur, _ = three_way_merge(van_doc, d, cur)
        out_bin = bytes(oead.byml.to_binary(cur, False, 2))
        return _wrap_yaz0(out_bin, was_yaz0)

    cur = docs[0]
    for d in docs[1:]:
        if isinstance(cur, oead.byml.Hash) and isinstance(d, oead.byml.Hash):
            for k, v in d.items():
                if k in cur and isinstance(cur[k], oead.byml.Array) and isinstance(v, oead.byml.Array):
                    cur[k], _ = _three_way_merge_array(oead.byml.Array(), v, cur[k])
                else:
                    cur[k] = v
        elif isinstance(cur, oead.byml.Array) and isinstance(d, oead.byml.Array):
            cur, _ = _three_way_merge_array(oead.byml.Array(), d, cur)
        else:
            cur = d
    out_bin = bytes(oead.byml.to_binary(cur, False, 2))
    return _wrap_yaz0(out_bin, was_yaz0)


def _merge_sarc_bytes(
    mod_blobs: Sequence[bytes],
    vanilla_blob: bytes | None,
    sarc_rel_path: str = "",
) -> bytes:
    """Merge multiple Switch SARC/pack files, with specialized GameData/SaveDataFormat/Map/BYML merging."""
    was_yaz0 = any(b[:4] == YAZ0_MAGIC for b in mod_blobs) or (
        vanilla_blob is not None and vanilla_blob[:4] == YAZ0_MAGIC
    )
    van_sarc_obj = None
    van_files: dict[str, bytes] = {}
    if vanilla_blob is not None:
        v_dec, _ = _unwrap_yaz0(vanilla_blob)
        if v_dec[:4] == SARC_MAGIC:
            van_sarc_obj = oead.Sarc(v_dec)
            van_files = {f.name: bytes(f.data) for f in van_sarc_obj.get_files()}

    # Track per-inner-file list of genuinely modified blobs across mods (ignoring Yaz0/serialization-only vanilla copies)
    changed_layers: dict[str, list[bytes]] = {}
    for blob in mod_blobs:
        dec, _ = _unwrap_yaz0(blob)
        if dec[:4] != SARC_MAGIC:
            continue
        s = oead.Sarc(dec)
        for f in s.get_files():
            fdata = bytes(f.data)
            if not van_files or f.name not in van_files or not _semantically_equal_to_vanilla(fdata, van_files[f.name]):
                changed_layers.setdefault(f.name, []).append(fdata)

    merged_files: dict[str, bytes] = dict(van_files)
    merged_save_flags: dict[str, int] = {}

    # Merge GameData/gamedata.ssarc FIRST so we can sync IsSave=True flags into savedataformat.ssarc
    gd_key = "GameData/gamedata.ssarc"
    if gd_key in changed_layers:
        gd_blobs = changed_layers.pop(gd_key)
        merged_gd, merged_save_flags = _merge_gamedata_sarc(gd_blobs, van_files.get(gd_key))
        merged_files[gd_key] = merged_gd

    sd_key = "GameData/savedataformat.ssarc"
    if sd_key in changed_layers or merged_save_flags:
        sd_blobs = changed_layers.pop(sd_key, [])
        if sd_blobs or (merged_save_flags and sd_key in van_files):
            merged_files[sd_key] = _merge_savedataformat_sarc(
                sd_blobs, van_files.get(sd_key), extra_save_flags=merged_save_flags
            )

    for fname, inner_blobs in changed_layers.items():
        van_inner = van_files.get(fname)
        first_dec, _ = _unwrap_yaz0(inner_blobs[0])
        if len(inner_blobs) == 1:
            if van_inner is not None and is_msbt(first_dec):
                merged_files[fname] = merge_msbt_bytes(inner_blobs, van_inner)
            else:
                merged_files[fname] = inner_blobs[0]
            continue
        if first_dec[:4] == SARC_MAGIC:
            if fname.lower().endswith(".sblarc"):
                # Merge complete .sblarc layout archives cleanly while skipping broken partial archives
                # (<50% of vanilla's file count, e.g. a 1-file Common.sblarc with a truncated __Combined.bntx).
                # Keep timg/__Combined.bntx & bgsh/* atomic from the last complete mod that changed textures/shaders,
                # repair any stale Wii U TevMode indices in Switch .bflyt files before diffing against vanilla,
                # and merge genuinely modified blyt/*.bflyt & anim/*.bflan across all complete mods.
                van_s_obj = oead.Sarc(_unwrap_yaz0(van_inner)[0]) if van_inner else None
                van_map = {sf.name: bytes(sf.data) for sf in van_s_obj.get_files()} if van_s_obj else {}
                van_cnt = len(van_map)
                complete_maps: list[tuple[bytes, dict[str, bytes]]] = []
                for b in inner_blobs:
                    b_dec, _ = _unwrap_yaz0(b)
                    if b_dec[:4] != SARC_MAGIC:
                        continue
                    s_cand = oead.Sarc(b_dec)
                    c_map = {sf.name: bytes(sf.data) for sf in s_cand.get_files()}
                    if van_cnt <= 10 or len(c_map) >= van_cnt // 2:
                        complete_maps.append((b, c_map))
                if not complete_maps:
                    merged_files[fname] = van_inner if van_inner is not None else inner_blobs[-1]
                elif van_s_obj is None:
                    merged_files[fname] = complete_maps[-1][0]
                else:
                    sblarc_out = dict(van_map)
                    for _, c_map in complete_maps:
                        for sn, sb in c_map.items():
                            vsb = van_map.get(sn)
                            if sn.lower().endswith(".bflyt") and sb[:6] == b"FLYT\xff\xfe":
                                sb, _ = repair_switch_bflyt_tev_modes(sb, vsb)
                            if vsb is None or sb != vsb:
                                sblarc_out[sn] = sb
                    sw = oead.SarcWriter.from_sarc(van_s_obj)
                    sw.files.clear()
                    for sn, sb in sblarc_out.items():
                        sw.files[sn] = sb
                    _, out_sb = sw.write()
                    merged_files[fname] = _wrap_yaz0(bytes(out_sb), any(b[:4] == YAZ0_MAGIC for b in inner_blobs) or (van_inner is not None and van_inner[:4] == YAZ0_MAGIC))
            else:
                merged_files[fname] = _merge_sarc_bytes(inner_blobs, van_inner, sarc_rel_path=fname)
        elif _is_byml(first_dec):
            merged_files[fname] = _merge_byml_bytes(inner_blobs, van_inner, inner_name=fname)
        elif _is_aamp(first_dec):
            merged_files[fname] = _merge_aamp_bytes(inner_blobs, van_inner, inner_name=fname)
        elif is_msbt(first_dec):
            merged_files[fname] = merge_msbt_bytes(inner_blobs, van_inner)
        elif is_bfevfl(first_dec):
            merged_files[fname] = merge_bfevfl_bytes(inner_blobs, van_inner)
        elif _is_blal(first_dec):
            merged_files[fname] = _merge_blal_bytes(inner_blobs, van_inner)
        else:
            merged_files[fname] = inner_blobs[-1]

    if van_sarc_obj is not None:
        writer = oead.SarcWriter.from_sarc(van_sarc_obj)
        writer.files.clear()
    else:
        writer = oead.SarcWriter(endian=oead.Endianness.Little)
        if not sarc_rel_path.lower().endswith(".sblarc") and any(
            k.lower().endswith((".bfres", ".sbfres", ".bntx")) for k in merged_files
        ):
            writer.set_min_alignment(0x1000)

    for name, fdata in merged_files.items():
        # Strip leftover Wii U .Tex2.sbfres when Switch .Tex.sbfres is present
        if name.endswith(".Tex2.sbfres") and name.replace(".Tex2.sbfres", ".Tex.sbfres") in merged_files:
            continue
        writer.files[name] = fdata
    _, out_sarc = writer.write()
    return _wrap_yaz0(bytes(out_sarc), was_yaz0)


def _merge_rstb_bytes(
    mod_blobs: Sequence[bytes],
    vanilla_blob: bytes | None,
) -> tuple[bytes, int]:
    """Merge multiple Switch RSTB files by taking the maximum 32-byte-aligned size per entry."""
    table = rstb.ResourceSizeTable(b"", be=False)
    blobs: list[bytes] = []
    if vanilla_blob is not None:
        blobs.append(vanilla_blob)
    blobs.extend(mod_blobs)

    max_sane_size = 256 * 1024 * 1024
    for blob in blobs:
        try:
            dec, _ = _unwrap_yaz0(blob)
            if _detect_rstb_big_endian(dec, False):
                continue
            t = rstb.ResourceSizeTable(dec, be=False)
        except Exception:
            continue
        if any(sz > max_sane_size for sz in t.crc32_map.values()) or any(
            sz > max_sane_size for sz in t.name_map.values()
        ):
            continue
        for crc, sz in t.crc32_map.items():
            if sz <= 0 or sz > max_sane_size:
                continue
            aligned = ((sz + 31) // 32) * 32
            if aligned > table.crc32_map.get(crc, 0):
                table.crc32_map[crc] = aligned
        for name, sz in t.name_map.items():
            if sz <= 0 or sz > max_sane_size:
                continue
            if name.lower().endswith((".tex1.bfres", ".tex2.bfres")):
                continue
            aligned = ((sz + 31) // 32) * 32
            if aligned > table.name_map.get(name, 0):
                table.name_map[name] = aligned

    buf = io.BytesIO()
    table.write(buf, be=False)
    total_entries = len(table.crc32_map) + len(table.name_map)
    return bytes(oead.yaz0.compress(buf.getvalue())), total_entries


def _collect_mod_file_paths(
    mod_path: Path, stage_parent: Path
) -> tuple[dict[str, Path], dict[str, Path], dict[str, Path]]:
    """Return (base_romfs_paths, dlc_romfs_paths, exefs_paths) keyed by relative path without loading into RAM."""
    base_files: dict[str, Path] = {}
    dlc_files: dict[str, Path] = {}
    exefs_files: dict[str, Path] = {}

    from .converter import canonicalize_botw_switch_romfs_rel

    if mod_path.is_dir():
        romfs = mod_path / "romfs"
        if romfs.is_dir():
            for fp in sorted(romfs.rglob("*")):
                if fp.is_file():
                    base_files[canonicalize_botw_switch_romfs_rel(fp.relative_to(romfs).as_posix())] = fp
        exefs = mod_path / "exefs"
        if exefs.is_dir():
            for fp in sorted(exefs.rglob("*")):
                if fp.is_file():
                    exefs_files[fp.relative_to(exefs).as_posix()] = fp
        # 1) Embedded dlc/01007EF00011F001/romfs
        emb_dlc = mod_path / "dlc" / BOTW_DLC_TID / "romfs"
        if emb_dlc.is_dir():
            for fp in sorted(emb_dlc.rglob("*")):
                if fp.is_file():
                    dlc_files[canonicalize_botw_switch_romfs_rel(fp.relative_to(emb_dlc).as_posix())] = fp
        else:
            # 2) Sibling emulator DLC folder, or 3) any detected Switch emulator's DLC load/disabled folder
            dlc_candidates: list[Path] = [
                mod_path.parent.parent / BOTW_DLC_TID / mod_path.name / "romfs",
                mod_path.parent.parent / f"{BOTW_DLC_TID}_disabled" / mod_path.name / "romfs",
                mod_path.parent.parent / BOTW_DLC_TID.lower() / mod_path.name / "romfs",
                mod_path.parent.parent / f"{BOTW_DLC_TID.lower()}_disabled" / mod_path.name / "romfs",
            ]
            for spec, base in detect_emulators(Platform.SWITCH):
                if base is None:
                    continue
                emu_mod_dir = find_emulator_mod_dir(spec.id, Game.BOTW, base_dir=base)
                if emu_mod_dir is None:
                    continue
                dlc_tid = BOTW_DLC_TID.lower() if spec.layout == "ryujinx" else BOTW_DLC_TID
                dlc_parent = emu_mod_dir.parent
                dlc_candidates.append(dlc_parent / dlc_tid / mod_path.name / "romfs")
                dlc_candidates.append(dlc_parent / f"{dlc_tid}_disabled" / mod_path.name / "romfs")
            for cand in dlc_candidates:
                if cand.is_dir():
                    for fp in sorted(cand.rglob("*")):
                        if fp.is_file():
                            dlc_files[canonicalize_botw_switch_romfs_rel(fp.relative_to(cand).as_posix())] = fp
                    break
        return base_files, dlc_files, exefs_files

    staged = stage_mod(mod_path, stage_parent)
    root = staged.root
    romfs = root / "romfs"
    if romfs.is_dir():
        for fp in sorted(romfs.rglob("*")):
            if fp.is_file():
                base_files[canonicalize_botw_switch_romfs_rel(fp.relative_to(romfs).as_posix())] = fp
    exefs = root / "exefs"
    if exefs.is_dir():
        for fp in sorted(exefs.rglob("*")):
            if fp.is_file():
                exefs_files[fp.relative_to(exefs).as_posix()] = fp
    dlc_romfs = root / "dlc" / BOTW_DLC_TID / "romfs"
    if dlc_romfs.is_dir():
        for fp in sorted(dlc_romfs.rglob("*")):
            if fp.is_file():
                dlc_files[canonicalize_botw_switch_romfs_rel(fp.relative_to(dlc_romfs).as_posix())] = fp
    return base_files, dlc_files, exefs_files


def _resolve_switch_vanilla(dumps_config_path: Path | None, target: ConversionTarget) -> Path | None:
    if dumps_config_path and dumps_config_path.is_file():
        cfg = load_dumps_config(dumps_config_path)
        found = _find_dump_root(cfg, target.game, target.platform, target.version) or _find_any_dump_root(
            cfg, target.game, target.platform
        )
        if found and found.is_dir():
            return found
    bcml_cfg = Path.home() / ".config" / "bcml" / "settings.json"
    if bcml_cfg.is_file():
        try:
            d = json.loads(bcml_cfg.read_text(encoding="utf-8"))
            nx = d.get("game_dir_nx")
            if nx and Path(nx).is_dir():
                return Path(nx)
        except Exception:
            pass
    return None


def _resolve_switch_vanilla_dlc(
    vanilla_romfs: Path | None,
    dumps_config_path: Path | None = None,
    target: ConversionTarget | None = None,
) -> Path | None:
    candidates: list[Path] = []
    if dumps_config_path and dumps_config_path.is_file() and target is not None:
        try:
            cfg = load_dumps_config(dumps_config_path)
            sec = cfg.get(target.game.value, {}).get(target.platform.value, {}).get(target.version, {})
            if isinstance(sec, dict):
                for key in ("dlc_romfs", "dlc", "aoc_romfs", "aoc"):
                    val = sec.get(key)
                    if val:
                        candidates.append(Path(str(val)))
        except Exception:
            pass
    if vanilla_romfs is not None:
        dump_parent = vanilla_romfs.parent.parent
        candidates.append(dump_parent / BOTW_DLC_TID / "romfs")
        candidates.append(dump_parent / BOTW_DLC_TID.lower() / "romfs")
        if dump_parent.is_dir():
            for sub in sorted(dump_parent.iterdir()):
                if sub.is_dir():
                    for tid in (BOTW_DLC_TID, BOTW_DLC_TID.lower()):
                        cand = sub / tid / "romfs"
                        if cand.is_dir():
                            candidates.append(cand)
    bcml_cfg = Path.home() / ".config" / "bcml" / "settings.json"
    if bcml_cfg.is_file():
        try:
            d = json.loads(bcml_cfg.read_text(encoding="utf-8"))
            aoc = d.get("aoc_dir_nx")
            if aoc:
                candidates.append(Path(aoc))
        except Exception:
            pass
    for c in candidates:
        if c.is_dir():
            return c
    return None


def _find_vanilla_file(vanilla_root: Path | None, rel: str, is_dlc: bool) -> Path | None:
    if vanilla_root is None:
        return None
    bases = (vanilla_root, vanilla_root / "0010") if is_dlc else (vanilla_root,)
    for base in bases:
        cand = base / rel
        if cand.is_file():
            return cand
    return None


_PATCH_NAME_RE = re.compile(r"(?:^|[_\-\s])(patch|fix|compat|addon|unofficial)(?:$|[_\-\s\d])", re.IGNORECASE)


def _read_mod_meta(mod_path: Path) -> tuple[str, list[str]]:
    """Read (mod_name, depends_list) from info.json if present inside a folder or archive."""
    name = mod_path.stem if mod_path.is_file() else mod_path.name
    depends: list[str] = []
    info_bytes: bytes | None = None
    if mod_path.is_dir():
        ip = mod_path / "info.json"
        if ip.is_file():
            info_bytes = ip.read_bytes()
    elif mod_path.is_file() and mod_path.suffix.lower() in {".zip", ".bnp"}:
        try:
            with zipfile.ZipFile(mod_path, "r") as zf:
                if "info.json" in zf.namelist():
                    info_bytes = zf.read("info.json")
        except Exception:
            pass
    if info_bytes:
        try:
            info = json.loads(info_bytes.decode("utf-8", errors="replace"))
            if isinstance(info, dict):
                if info.get("name"):
                    name = str(info["name"])
                raw_deps = info.get("depends") or []
                if isinstance(raw_deps, list):
                    for d in raw_deps:
                        if isinstance(d, str) and d.strip():
                            depends.append(d.strip())
                        elif isinstance(d, dict) and d.get("name"):
                            depends.append(str(d["name"]).strip())
        except Exception:
            pass
    return name, depends


def order_mods_by_dependencies(source_paths: Sequence[Path]) -> tuple[list[Path], list[str]]:
    """Order mods so base mods/dependencies load before dependents and patch/fix mods.

    Returns (ordered_paths, warnings).
    """
    paths = [Path(p) for p in source_paths]
    metas = [_read_mod_meta(p) for p in paths]
    warnings: list[str] = []

    def _norm(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", s.lower())

    norm_keys = [_norm(name) for name, _ in metas]
    stem_keys = [_norm(p.stem if p.is_file() else p.name) for p in paths]

    # Build dependency graph (idx depends on dep_idx)
    deps_of: dict[int, set[int]] = {i: set() for i in range(len(paths))}
    for i, (mname, dep_list) in enumerate(metas):
        for dep in dep_list:
            dep_base = dep.split("==")[0].strip()
            dn = _norm(dep_base)
            matched = [
                j
                for j in range(len(paths))
                if j != i and (dn in norm_keys[j] or dn in stem_keys[j] or norm_keys[j] in dn)
            ]
            if matched:
                deps_of[i].update(matched)
            else:
                warnings.append(f"Mod '{mname}' declares missing dependency '{dep_base}' (not in merge list).")

    # Base mods (tier 0) before small patch/fix/compat mods (tier 1), preserving user order within each tier.
    # Full standalone mods that happen to have "fix" in their filename (e.g. shipping ActorInfo.product.sbyml)
    # stay in tier 0 so they don't accidentally override major overhauls.
    def _is_small_patch(p: Path) -> bool:
        name = p.stem if p.is_file() else p.name
        if not _PATCH_NAME_RE.search(name):
            return False
        if p.is_dir() and (p / "romfs" / "Actor" / "ActorInfo.product.sbyml").is_file():
            return False
        return True

    tiers = [1 if _is_small_patch(p) else 0 for p in paths]

    ordered_idx: list[int] = []
    remaining = set(range(len(paths)))
    while remaining:
        ready = [i for i in remaining if not (deps_of[i] & remaining)]
        if not ready:
            # Cycle fallback: pick lowest tier, then original index
            ready = list(remaining)
        ready.sort(key=lambda i: (tiers[i], i))
        pick = ready[0]
        ordered_idx.append(pick)
        remaining.remove(pick)

    return [paths[i] for i in ordered_idx], warnings


def merge_switch_mods(
    source_paths: Sequence[Path],
    output_dir: Path,
    target: ConversionTarget | None = None,
    merged_name: str = "merged_mods",
    dumps_config_path: Path | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
) -> MergeResult:
    """Merge 2+ Switch BotW mods into a single unified Switch mod .zip."""
    if len(source_paths) < 2:
        raise ValueError("merge_switch_mods requires at least 2 mod paths.")
    tgt = target or ConversionTarget.parse("botw_switch_1.5.0")
    if tgt.game != Game.BOTW or tgt.platform != Platform.SWITCH:
        raise ValueError("Mod merging is currently supported for BotW Switch targets (e.g. botw_switch_1.5.0).")

    vanilla_romfs = _resolve_switch_vanilla(dumps_config_path, tgt)
    vanilla_dlc_romfs = _resolve_switch_vanilla_dlc(vanilla_romfs, dumps_config_path=dumps_config_path, target=tgt)
    ordered_paths, dep_warnings = order_mods_by_dependencies(source_paths)
    warnings: list[str] = list(dep_warnings)
    if vanilla_romfs is None:
        warnings.append("No Switch vanilla dump configured; SARC/ActorInfo merges will use union fallback.")

    output_dir.mkdir(parents=True, exist_ok=True)
    out_zip = output_dir / f"{merged_name}_{tgt.game.value}_{tgt.platform.value}_{tgt.version}.zip"

    base_layers: dict[str, list[Path]] = {}
    dlc_layers: dict[str, list[Path]] = {}
    exefs_layers: dict[str, list[Path]] = {}
    mod_names: list[str] = []

    with tempfile.TemporaryDirectory(prefix=".zmc_merge_", dir=output_dir) as td:
        td_path = Path(td)
        for idx, sp in enumerate(ordered_paths, 1):
            sp = Path(sp)
            if not sp.exists():
                raise FileNotFoundError(f"Mod path not found: {sp}")
            mod_names.append(sp.stem if sp.is_file() else sp.name)
            if progress_cb:
                progress_cb(int((idx / (len(ordered_paths) + 2)) * 45), f"Indexing {sp.name} ({idx}/{len(ordered_paths)})…")
            b_files, d_files, e_files = _collect_mod_file_paths(sp, td_path / f"stage_{idx:02d}")
            for rel, fp in b_files.items():
                base_layers.setdefault(rel, []).append(fp)
            for rel, fp in d_files.items():
                dlc_layers.setdefault(rel, []).append(fp)
            for rel, fp in e_files.items():
                exefs_layers.setdefault(rel, []).append(fp)

        merged_root = td_path / "merged_out"
        merged_romfs = merged_root / "romfs"
        merged_exefs = merged_root / "exefs"
        merged_dlc_romfs = merged_root / "dlc" / BOTW_DLC_TID / "romfs"
        merged_romfs.mkdir(parents=True, exist_ok=True)

        merged_sarcs = 0
        merged_actorinfo_count = 0
        merged_rstb_entries = 0

        total_merge_items = max(1, len(base_layers) + len(dlc_layers))
        done_merge_items = 0

        def _process_tree(layers: dict[str, list[Path]], out_base: Path, is_dlc: bool) -> None:
            nonlocal merged_sarcs, merged_actorinfo_count, merged_rstb_entries, done_merge_items
            van_root = vanilla_dlc_romfs if is_dlc else vanilla_romfs
            for rel, paths in sorted(layers.items()):
                done_merge_items += 1
                if progress_cb and (done_merge_items == 1 or done_merge_items % 100 == 0 or len(paths) > 1):
                    pct = 45 + int((done_merge_items / total_merge_items) * 30)
                    progress_cb(pct, f"Merging files ({done_merge_items}/{total_merge_items})…")
                # Skip loose leftover Wii U .Tex2.sbfres when Switch .Tex.sbfres exists
                if rel.endswith(".Tex2.sbfres") and rel.replace(".Tex2.sbfres", ".Tex.sbfres") in layers:
                    continue
                dst = out_base / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                if len(paths) == 1:
                    if rel.lower().endswith(".msbt") or (
                        rel.startswith("Pack/Bootup_") and rel.endswith(".pack")
                    ):
                        van_p = _find_vanilla_file(van_root, rel, is_dlc=is_dlc)
                        if van_p is not None:
                            van_b = van_p.read_bytes()
                            if rel.lower().endswith(".msbt"):
                                dst.write_bytes(merge_msbt_bytes([paths[0].read_bytes()], van_b))
                            else:
                                dst.write_bytes(_merge_sarc_bytes([paths[0].read_bytes()], van_b, sarc_rel_path=rel))
                                merged_sarcs += 1
                            continue
                    shutil.copy2(paths[0], dst)
                    continue

                van_p = _find_vanilla_file(van_root, rel, is_dlc=is_dlc)
                van_b = van_p.read_bytes() if van_p else None

                if rel == "Actor/ActorInfo.product.sbyml":
                    out_b, cnt = _merge_actorinfo_bytes([p.read_bytes() for p in paths], van_b)
                    merged_actorinfo_count = cnt
                    dst.write_bytes(out_b)
                elif rel == "System/Resource/ResourceSizeTable.product.srsizetable":
                    out_b, cnt = _merge_rstb_bytes([p.read_bytes() for p in paths], van_b)
                    merged_rstb_entries = cnt
                    dst.write_bytes(out_b)
                elif Path(rel).suffix.lower() in SARC_EXTS:
                    dst.write_bytes(_merge_sarc_bytes([p.read_bytes() for p in paths], van_b, sarc_rel_path=rel))
                    merged_sarcs += 1
                elif rel.lower().endswith((".smubin", ".mubin", ".sbyml", ".byml", ".byaml", ".sbquestpack")):
                    dst.write_bytes(_merge_byml_bytes([p.read_bytes() for p in paths], van_b, inner_name=rel))
                elif rel.lower().endswith(".msbt"):
                    dst.write_bytes(merge_msbt_bytes([p.read_bytes() for p in paths], van_b))
                elif rel.lower().endswith(".bfevfl"):
                    dst.write_bytes(merge_bfevfl_bytes([p.read_bytes() for p in paths], van_b))
                elif rel.lower().endswith(".blal"):
                    dst.write_bytes(_merge_blal_bytes([p.read_bytes() for p in paths], van_b))
                else:
                    # Non-mergeable asset (e.g. .sbfres, .bfstm): last genuinely modified mod wins
                    winner = paths[-1]
                    if van_b is not None:
                        for cand in reversed(paths):
                            try:
                                if not _semantically_equal_to_vanilla(cand.read_bytes(), van_b):
                                    winner = cand
                                    break
                            except Exception:
                                winner = cand
                                break
                    shutil.copy2(winner, dst)

        def _fold_loose_mainfield_statics_into_pack(
            out_base: Path,
            pack_rel: str,
            van_pack_path: Path | None,
            is_dlc: bool,
        ) -> int:
            """Merge loose Map/MainField/*/*_Static.smubin & *_TeraTree.sblwp into TitleBG.pack / AocMainField.pack.

            On Switch, BotW reads MainField Static maps from TitleBG.pack (Base) and AocMainField.pack (DLC).
            Mods converted from older builds or Cemu packs (e.g. Relics of the Past, Rebuild Hyrule) often ship
            loose MainField *_Static.smubin files without packing them into AocMainField.pack/TitleBG.pack,
            causing Switch to ignore their static map objects (such as Relics' New Game Plus EventTag).
            """
            mf_dir = out_base / "Map" / "MainField"
            if not mf_dir.is_dir():
                return 0
            loose_files = sorted(
                p
                for p in mf_dir.rglob("*")
                if p.is_file()
                and p.parent != mf_dir
                and (p.name.endswith("_Static.smubin") or p.name.endswith("_TeraTree.sblwp"))
            )
            if not loose_files:
                return 0
            pack_path = out_base / pack_rel
            base_pack_bytes: bytes | None = None
            if pack_path.is_file():
                base_pack_bytes = pack_path.read_bytes()
            elif van_pack_path is not None and van_pack_path.is_file():
                base_pack_bytes = van_pack_path.read_bytes()
            if base_pack_bytes is None or base_pack_bytes[:4] != SARC_MAGIC:
                return 0

            van_inner_map: dict[str, bytes] = {}
            if van_pack_path is not None and van_pack_path.is_file():
                try:
                    vs_pack = oead.Sarc(van_pack_path.read_bytes())
                    van_inner_map = {vf.name: bytes(vf.data) for vf in vs_pack.get_files()}
                except Exception:
                    van_inner_map = {}

            cur_sarc = oead.Sarc(base_pack_bytes)
            writer = oead.SarcWriter.from_sarc(cur_sarc)
            folded = 0
            for lp in loose_files:
                rel = lp.relative_to(out_base).as_posix()
                loose_b = lp.read_bytes()
                van_b_in = van_inner_map.get(rel)
                pack_b_in = bytes(writer.files[rel]) if rel in writer.files else None

                if van_b_in is not None and _semantically_equal_to_vanilla(loose_b, van_b_in):
                    merged_b = pack_b_in if pack_b_in is not None else loose_b
                elif rel.endswith(".smubin") and pack_b_in is not None and pack_b_in != loose_b:
                    if van_b_in is not None and _semantically_equal_to_vanilla(pack_b_in, van_b_in):
                        merged_b = loose_b
                    else:
                        merged_b = _merge_byml_bytes([pack_b_in, loose_b], van_b_in, inner_name=rel)
                else:
                    merged_b = loose_b

                if pack_b_in is None or merged_b != pack_b_in:
                    writer.files[rel] = merged_b
                    folded += 1
                if is_dlc:
                    # Keep DLC loose copy in sync with AocMainField.pack
                    if merged_b != loose_b:
                        lp.write_bytes(merged_b)
                else:
                    # Vanilla Switch Base has no loose MainField *_Static.smubin outside TitleBG.pack
                    lp.unlink(missing_ok=True)

            if folded > 0:
                pack_path.parent.mkdir(parents=True, exist_ok=True)
                _, out_pack = writer.write()
                pack_path.write_bytes(bytes(out_pack))
            return folded

        if progress_cb:
            progress_cb(45, "Merging ActorInfo, GameData, Map, SARC packs, and RSTB…")
        _process_tree(base_layers, merged_romfs, is_dlc=False)
        _fold_loose_mainfield_statics_into_pack(
            merged_romfs,
            "Pack/TitleBG.pack",
            _find_vanilla_file(vanilla_romfs, "Pack/TitleBG.pack", is_dlc=False),
            is_dlc=False,
        )
        if dlc_layers:
            merged_dlc_romfs.mkdir(parents=True, exist_ok=True)
            _process_tree(dlc_layers, merged_dlc_romfs, is_dlc=True)
            _fold_loose_mainfield_statics_into_pack(
                merged_dlc_romfs,
                "Pack/AocMainField.pack",
                _find_vanilla_file(vanilla_dlc_romfs, "Pack/AocMainField.pack", is_dlc=True),
                is_dlc=True,
            )
        if exefs_layers:
            merged_exefs.mkdir(parents=True, exist_ok=True)
            for rel, paths in sorted(exefs_layers.items()):
                if len(paths) > 1:
                    warnings.append(
                        f"Multiple mods supply exefs/{rel}; keeping the last one in load order."
                    )
                if Path(rel).name.lower().startswith("subsdk"):
                    warnings.append(
                        f"Native exefs/{rel} (exlaunch plugin) passed through verbatim; "
                        f"verify it matches target {tgt.version} (version-mismatched subsdk binaries self-disable)."
                    )
                dst = merged_exefs / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(paths[-1], dst)

        # Sanitize Wii U leftovers (.sbeco, BLAL, XLNK, MSBT, .Tex2.sbfres, cyclic .bas, etc.) inside
        # Pack/*.pack and Actor/Pack/*.sbactorpack (both Base and DLC)
        sarc_targets = (
            list(merged_romfs.glob("Pack/*.pack"))
            + list(merged_romfs.glob("Layout/*.sblarc"))
            + list(merged_romfs.glob("Actor/Pack/*.sbactorpack"))
        )
        if dlc_layers and merged_dlc_romfs.is_dir():
            sarc_targets += list(merged_dlc_romfs.glob("Pack/*.pack")) + list(
                merged_dlc_romfs.glob("Actor/Pack/*.sbactorpack")
            )
        for sarc_p in sarc_targets:
            try:
                raw_orig = sarc_p.read_bytes()
                raw_p, was_yaz0_p = _unwrap_yaz0(raw_orig)
                if raw_p[:4] != SARC_MAGIC:
                    continue
                is_dlc_sarc = dlc_layers and merged_dlc_romfs in sarc_p.parents
                rel_p = sarc_p.relative_to(merged_dlc_romfs if is_dlc_sarc else merged_romfs).as_posix()
                van_p = _find_vanilla_file(vanilla_dlc_romfs if is_dlc_sarc else vanilla_romfs, rel_p, is_dlc=is_dlc_sarc)
                van_b = _unwrap_yaz0(van_p.read_bytes())[0] if van_p else None
                san_b, san_changed = _sanitize_switch_sarc(
                    raw_p, van_b, warnings, rel_p, mod_romfs_root=merged_romfs
                )
                if san_changed:
                    raw_p = san_b
                s_obj = oead.Sarc(raw_p)
                names = {f.name for f in s_obj.get_files()}
                bad_tex2 = [
                    n for n in names if n.endswith(".Tex2.sbfres") and n.replace(".Tex2.sbfres", ".Tex.sbfres") in names
                ]
                if bad_tex2:
                    w = oead.SarcWriter.from_sarc(s_obj)
                    for n in bad_tex2:
                        w.files.pop(n, None)
                    _, out_b = w.write()
                    raw_p = bytes(out_b)
                    san_changed = True
                # Guard against partial/broken .sblarc inside single-mod Pack/*.pack (e.g. 1-file Title.sblarc)
                if van_b is not None and van_b[:4] == SARC_MAGIC:
                    s_cur = oead.Sarc(raw_p)
                    v_cur = oead.Sarc(van_b)
                    v_map = {vf.name: bytes(vf.data) for vf in v_cur.get_files()}
                    bad_sblarcs: list[str] = []
                    for cf in s_cur.get_files():
                        if cf.name.lower().endswith(".sblarc") and cf.name in v_map:
                            try:
                                c_cnt = len(list(oead.Sarc(_unwrap_yaz0(bytes(cf.data))[0]).get_files()))
                                v_cnt = len(list(oead.Sarc(_unwrap_yaz0(v_map[cf.name])[0]).get_files()))
                                if v_cnt > 5 and c_cnt < v_cnt // 2:
                                    bad_sblarcs.append(cf.name)
                            except Exception:
                                pass
                    if bad_sblarcs:
                        w = oead.SarcWriter.from_sarc(s_cur)
                        for n in bad_sblarcs:
                            w.files[n] = v_map[n]
                            warnings.append(f"Restored complete vanilla {n} in {rel_p} (replaced broken partial .sblarc)")
                        _, out_b = w.write()
                        raw_p = bytes(out_b)
                        san_changed = True
                if san_changed:
                    sarc_p.write_bytes(_wrap_yaz0(raw_p, was_yaz0_p))
            except Exception:
                pass

        # Auto-repair any scrambled Switch BFRES FVTX AttribDicts (e.g. Second Wind / older Switch conversions)
        if progress_cb:
            progress_cb(76, "Repairing Switch BFRES vertex attributes…")
        repaired_bfres_files, _ = repair_switch_bfres_tree(merged_root)

        # Upgrade any 32-bit Wii U ActorInfo instSize values (both vanilla and custom mod actors)
        ai_path = merged_romfs / "Actor" / "ActorInfo.product.sbyml"
        if ai_path.is_file():
            van_ai = (vanilla_romfs / "Actor" / "ActorInfo.product.sbyml") if vanilla_romfs else None
            _upgrade_switch_actor_info(
                ai_path,
                van_ai if (van_ai and van_ai.is_file()) else None,
                from_wiiu=False,
                warnings=warnings,
                romfs_dir=merged_romfs,
                vanilla_romfs_dir=vanilla_romfs,
            )

        # Rebuild Switch 64-bit RSTB covering ALL loose & merged inner SARC resources (Bootup/GameData/TitleBG/DLC)
        if progress_cb:
            progress_cb(80, "Rebuilding Switch 64-bit RSTB…")
        out_rstb = merged_romfs / "System" / "Resource" / "ResourceSizeTable.product.srsizetable"
        van_rstb = (
            vanilla_romfs / "System" / "Resource" / "ResourceSizeTable.product.srsizetable"
            if vanilla_romfs
            else None
        )
        if van_rstb is not None and van_rstb.is_file():
            _rebuild_botw_rstb(
                merged_romfs,
                van_rstb,
                out_rstb,
                big_endian=False,
                dlc_romfs_dir=merged_dlc_romfs if dlc_layers else None,
                vanilla_romfs_dir=vanilla_romfs,
                vanilla_dlc_romfs_dir=vanilla_dlc_romfs,
                merge_existing_rstb=True,
            )
            rt_dec, _ = _unwrap_yaz0(out_rstb.read_bytes())
            rt_final = rstb.ResourceSizeTable(rt_dec, be=False)
            merged_rstb_entries = len(rt_final.crc32_map) + len(rt_final.name_map)

        if progress_cb:
            progress_cb(86, "Validating merged mod…")
        val_report = validate_output_tree(merged_root, tgt.game, tgt.platform)

        all_out_files = [fp for fp in sorted(merged_root.rglob("*")) if fp.is_file()]
        total_out = max(1, len(all_out_files))
        if progress_cb:
            progress_cb(90, f"Packing {out_zip.name}…")
        total_files = 0
        with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            for idx_f, fp in enumerate(all_out_files, 1):
                zf.write(fp, fp.relative_to(merged_root).as_posix())
                total_files += 1
                if progress_cb and (idx_f % 100 == 0 or idx_f == total_out):
                    pct = 90 + int((idx_f / total_out) * 9)
                    progress_cb(pct, f"Packing {out_zip.name} ({idx_f}/{total_out})…")

    if progress_cb:
        progress_cb(100, "Merge complete.")

    return MergeResult(
        output_zip_path=out_zip,
        merged_mods=mod_names,
        total_files=total_files,
        merged_sarcs=merged_sarcs,
        merged_actorinfo_count=merged_actorinfo_count,
        merged_rstb_entries=merged_rstb_entries,
        repaired_bfres_files=repaired_bfres_files,
        has_dlc=bool(dlc_layers),
        warnings=warnings,
        validation_passed=val_report.passed,
        validation_issues=val_report.issues,
    )
