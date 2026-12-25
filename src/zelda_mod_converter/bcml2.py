"""Native BCML 2.x legacy .bnp merger for Wii U -> Switch BotW mods.

BCML 3.x removed BCML 2.x upgrade support (and crashes with KeyError('Definition') inside
`bcml.upgrade.convert_old_mod` because `rules_to_info(..., delete_old=True)` deletes
`rules.txt` right before `parse_rules` tries to re-read it). This module natively applies
BCML 2.x merge logs (`logs/packs.log`, `logs/actorinfo.yml`, `logs/deepmerge.yml`) onto
Switch vanilla resources so classic BCML 2.x `.bnp` mods convert end-to-end without BCML 3.x.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import oead
import yaml

YAZ0_MAGIC = b"Yaz0"

BCML2_LOG_FILES = {
    "packs.log",
    "rstb.log",
    "actorinfo.yml",
    "deepmerge.yml",
    "gamedata.yml",
    "savedata.yml",
    "map.yml",
}


@dataclass(slots=True)
class _TaggedValue:
    tag: str
    value: Any


class _BcmlYamlLoader(yaml.SafeLoader):
    """YAML loader preserving BCML 2.x AAMP/BYML custom tags (!list, !obj, !str32, etc.)."""


def _construct_tagged(loader: yaml.SafeLoader, tag_suffix: str, node: yaml.Node) -> _TaggedValue:
    if isinstance(node, yaml.MappingNode):
        val: Any = loader.construct_mapping(node, deep=True)
    elif isinstance(node, yaml.SequenceNode):
        val = loader.construct_sequence(node, deep=True)
    else:
        val = loader.construct_scalar(node)
    return _TaggedValue(tag=tag_suffix.lstrip("!"), value=val)


_BcmlYamlLoader.add_multi_constructor("!", _construct_tagged)


def _load_bcml_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_BcmlYamlLoader)


def _unwrap_yaz0(data: bytes) -> tuple[bytes, bool]:
    if data[:4] == YAZ0_MAGIC:
        return bytes(oead.yaz0.decompress(data)), True
    return data, False


def _wrap_yaz0(data: bytes, was_yaz0: bool) -> bytes:
    return bytes(oead.yaz0.compress(data)) if was_yaz0 else data


def is_bcml2_bnp(staged_root: Path) -> bool:
    """Return True if `staged_root` is a legacy BCML 2.x .bnp (no info.json, has v2 logs)."""
    if (staged_root / "info.json").is_file():
        return False
    logs_dir = staged_root / "logs"
    if not logs_dir.is_dir():
        return False
    for p in logs_dir.iterdir():
        if p.is_file() and (p.name.lower() in BCML2_LOG_FILES or "texts" in p.name.lower()):
            return True
    return False


def _to_byml_value(val: Any) -> Any:
    """Convert parsed YAML value (possibly tagged) into a properly typed oead BYML object."""
    if isinstance(val, _TaggedValue):
        tag = val.tag.lower()
        inner = val.value
        if tag in {"u", "u32"}:
            return oead.U32(int(inner))
        if tag in {"s", "s32", "i", "int"}:
            return oead.S32(int(inner))
        if tag in {"l", "s64"}:
            return oead.S64(int(inner))
        if tag in {"u64"}:
            return oead.U64(int(inner))
        if tag in {"f", "f32", "float"}:
            return oead.F32(float(inner))
        if tag in {"f64"}:
            return oead.F64(float(inner))
        return _to_byml_value(inner)
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return oead.S32(val)
    if isinstance(val, float):
        return oead.F32(val)
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        return oead.byml.Array([_to_byml_value(x) for x in val])
    if isinstance(val, dict):
        return oead.byml.Hash({str(k): _to_byml_value(v) for k, v in val.items()})
    return val


def _aamp_name(key: Any) -> oead.aamp.Name:
    if isinstance(key, int):
        return oead.aamp.Name(key & 0xFFFFFFFF)
    s = str(key)
    if s.isdigit():
        return oead.aamp.Name(int(s) & 0xFFFFFFFF)
    return oead.aamp.Name(s)


def _to_aamp_param(val: Any, existing: oead.aamp.Parameter | None = None) -> oead.aamp.Parameter:
    """Convert a YAML (possibly tagged) value into a typed oead.aamp.Parameter."""
    if isinstance(val, _TaggedValue):
        tag = val.tag.lower()
        v = val.value
        if tag == "str32":
            return oead.aamp.Parameter(oead.FixedSafeString32(str(v)))
        if tag == "str64":
            return oead.aamp.Parameter(oead.FixedSafeString64(str(v)))
        if tag == "str256":
            return oead.aamp.Parameter(oead.FixedSafeString256(str(v)))
        if tag == "strref":
            return oead.aamp.Parameter(str(v))
        if tag == "vec2" and isinstance(v, (list, tuple)) and len(v) == 2:
            return oead.aamp.Parameter(oead.Vector2f(float(v[0]), float(v[1])))
        if tag == "vec3" and isinstance(v, (list, tuple)) and len(v) == 3:
            return oead.aamp.Parameter(oead.Vector3f(float(v[0]), float(v[1]), float(v[2])))
        if tag == "vec4" and isinstance(v, (list, tuple)) and len(v) == 4:
            return oead.aamp.Parameter(oead.Vector4f(float(v[0]), float(v[1]), float(v[2]), float(v[3])))
        if tag == "color" and isinstance(v, (list, tuple)) and len(v) == 4:
            return oead.aamp.Parameter(oead.Color4f(float(v[0]), float(v[1]), float(v[2]), float(v[3])))
        if tag in {"u", "u32"}:
            return oead.aamp.Parameter(oead.U32(int(v)))
        if tag in {"s", "s32", "int"}:
            return oead.aamp.Parameter(oead.S32(int(v)))
        if tag in {"f", "f32", "float"}:
            return oead.aamp.Parameter(float(v))
        return _to_aamp_param(v, existing=existing)

    # Preserve existing parameter type when patching an existing AAMP entry
    if existing is not None:
        t = existing.type()
        PT = oead.aamp.Parameter.Type
        if t == PT.Bool:
            return oead.aamp.Parameter(bool(val))
        if t == PT.Int:
            return oead.aamp.Parameter(oead.S32(int(val)))
        if t == PT.U32:
            return oead.aamp.Parameter(oead.U32(int(val)))
        if t == PT.F32:
            return oead.aamp.Parameter(float(val))
        if t == PT.String32:
            return oead.aamp.Parameter(oead.FixedSafeString32(str(val)))
        if t == PT.String64:
            return oead.aamp.Parameter(oead.FixedSafeString64(str(val)))
        if t == PT.String256:
            return oead.aamp.Parameter(oead.FixedSafeString256(str(val)))
        if t == PT.StringRef:
            return oead.aamp.Parameter(str(val))

    if isinstance(val, bool):
        return oead.aamp.Parameter(val)
    if isinstance(val, int):
        return oead.aamp.Parameter(oead.S32(val))
    if isinstance(val, float):
        return oead.aamp.Parameter(val)
    if isinstance(val, str):
        if len(val.encode("utf-8")) < 32:
            return oead.aamp.Parameter(oead.FixedSafeString32(val))
        if len(val.encode("utf-8")) < 64:
            return oead.aamp.Parameter(oead.FixedSafeString64(val))
        return oead.aamp.Parameter(oead.FixedSafeString256(val))
    return oead.aamp.Parameter(str(val))


def _patch_aamp_list(target_list: oead.aamp.ParameterList, patch: Any) -> None:
    if isinstance(patch, _TaggedValue):
        patch = patch.value
    if not isinstance(patch, dict):
        return
    for obj_key, obj_patch in (patch.get("objects") or {}).items():
        if isinstance(obj_patch, _TaggedValue):
            obj_patch = obj_patch.value
        if not isinstance(obj_patch, dict):
            continue
        oname = _aamp_name(obj_key)
        pobj = target_list.objects.get(oname)
        if pobj is None:
            pobj = oead.aamp.ParameterObject()
        for pk, pv in obj_patch.items():
            pname = _aamp_name(pk)
            existing = pobj.params.get(pname)
            pobj.params[pname] = _to_aamp_param(pv, existing=existing)
        target_list.objects[oname] = pobj

    for sub_key, sub_patch in (patch.get("lists") or {}).items():
        sname = _aamp_name(sub_key)
        slist = target_list.lists.get(sname)
        if slist is None:
            slist = oead.aamp.ParameterList()
        _patch_aamp_list(slist, sub_patch)
        target_list.lists[sname] = slist


def _deep_merge_byml(target: Any, patch: Any) -> Any:
    if isinstance(target, (dict, oead.byml.Hash)) and isinstance(patch, dict):
        for k, v in patch.items():
            sk = str(k)
            if sk in target and isinstance(target[sk], (dict, oead.byml.Hash)) and isinstance(v, dict):
                _deep_merge_byml(target[sk], v)
            else:
                target[sk] = _to_byml_value(v)
        return target
    return _to_byml_value(patch)


def _normalize_bcml2_rel(raw_path: str) -> tuple[bool, str]:
    """Map a BCML 2.x path (content/... or aoc/0010/...) into (is_dlc, romfs_relative_path)."""
    p = raw_path.replace("\\", "/").lstrip("/")
    low = p.lower()
    if low.startswith("aoc/0010/"):
        return True, p[len("aoc/0010/") :]
    if low.startswith("aoc/"):
        return True, p[len("aoc/") :]
    if low.startswith("content/"):
        return False, p[len("content/") :]
    if low.startswith("romfs/"):
        return False, p[len("romfs/") :]
    return False, p


def _resolve_van_file(
    is_dlc: bool,
    rel: str,
    dst_dump: Path | None,
    dst_dlc_dump: Path | None,
) -> Path | None:
    if is_dlc and dst_dlc_dump is not None:
        for base in (dst_dlc_dump, dst_dlc_dump / "0010"):
            cand = base / rel
            if cand.is_file():
                return cand
    if dst_dump is not None:
        cand = dst_dump / rel
        if cand.is_file():
            return cand
    return None


def _out_file_path(out_stage: Path, is_dlc: bool, rel: str, dlc_tid: str) -> Path:
    if is_dlc:
        return out_stage / "dlc" / dlc_tid / "romfs" / rel
    return out_stage / "romfs" / rel


def apply_bcml2_logs(
    staged_root: Path,
    out_stage: Path,
    *,
    dst_dump: Path | None,
    dst_dlc_dump: Path | None,
    dlc_tid: str,
    warnings: list[str],
) -> None:
    """Apply BCML 2.x logs (packs.log, actorinfo.yml, deepmerge.yml) onto Switch outputs in `out_stage`."""
    logs_dir = staged_root / "logs"
    if not logs_dir.is_dir():
        return

    # 1. Partial SARC packs listed in logs/packs.log: overlay mod entries onto Switch vanilla SARCs
    packs_log = logs_dir / "packs.log"
    if packs_log.is_file() and dst_dump is not None:
        merged_packs = 0
        try:
            reader = csv.DictReader(io.StringIO(packs_log.read_text(encoding="utf-8", errors="replace")))
            seen_rel: set[tuple[bool, str]] = set()
            for row in reader:
                raw_p = (row.get("path") or row.get("name") or "").strip()
                if not raw_p:
                    continue
                is_dlc, rel = _normalize_bcml2_rel(raw_p)
                if (is_dlc, rel) in seen_rel or rel.lower().endswith(".sstera"):
                    continue
                seen_rel.add((is_dlc, rel))
                out_p = _out_file_path(out_stage, is_dlc, rel, dlc_tid)
                if not out_p.is_file():
                    continue
                van_p = _resolve_van_file(is_dlc, rel, dst_dump, dst_dlc_dump)
                if van_p is None:
                    continue
                mod_dec, mod_yaz0 = _unwrap_yaz0(out_p.read_bytes())
                van_dec, _ = _unwrap_yaz0(van_p.read_bytes())
                if mod_dec[:4] != b"SARC" or van_dec[:4] != b"SARC":
                    continue
                mod_sarc = oead.Sarc(mod_dec)
                van_sarc = oead.Sarc(van_dec)
                mod_files = {f.name: bytes(f.data) for f in mod_sarc.get_files()}
                van_files = {f.name: bytes(f.data) for f in van_sarc.get_files()}
                # Only merge when mod SARC is a partial diff subset missing vanilla entries
                if len(mod_files) < len(van_files) and any(k not in mod_files for k in van_files):
                    writer = oead.SarcWriter.from_sarc(van_sarc)
                    writer.set_endianness(oead.Endianness.Little)
                    for k, v in mod_files.items():
                        writer.files[k] = v
                    _, merged_bytes = writer.write()
                    out_p.write_bytes(_wrap_yaz0(bytes(merged_bytes), mod_yaz0))
                    merged_packs += 1
        except Exception as exc:
            warnings.append(f"BCML 2.x packs.log merge warning: {exc}")
        if merged_packs:
            warnings.append(f"Merged {merged_packs} BCML 2.x partial SARC pack(s) onto Switch vanilla.")

    # 2. ActorInfo patch (logs/actorinfo.yml)
    ai_log = logs_dir / "actorinfo.yml"
    if ai_log.is_file():
        try:
            ai_patch = _load_bcml_yaml(ai_log.read_text(encoding="utf-8", errors="replace"))
            if isinstance(ai_patch, dict) and ai_patch:
                out_ai = out_stage / "romfs" / "Actor" / "ActorInfo.product.sbyml"
                base_ai = out_ai if out_ai.is_file() else _resolve_van_file(False, "Actor/ActorInfo.product.sbyml", dst_dump, dst_dlc_dump)
                if base_ai is not None and base_ai.is_file():
                    dec, was_yaz0 = _unwrap_yaz0(base_ai.read_bytes())
                    doc = oead.byml.from_binary(dec)
                    actors = doc["Actors"]
                    hashes = doc["Hashes"]
                    hash_to_idx = {int(h): i for i, h in enumerate(hashes)}
                    patched_n = 0
                    added_n = 0
                    new_entries: list[tuple[int, oead.byml.Hash]] = []
                    for k, patch_obj in ai_patch.items():
                        h_int = int(k) & 0xFFFFFFFF
                        if isinstance(patch_obj, _TaggedValue):
                            patch_obj = patch_obj.value
                        if not isinstance(patch_obj, dict):
                            continue
                        if h_int in hash_to_idx:
                            _deep_merge_byml(actors[hash_to_idx[h_int]], patch_obj)
                            patched_n += 1
                        else:
                            new_entries.append((h_int, _to_byml_value(patch_obj)))
                            added_n += 1
                    if new_entries:
                        combined = [(int(hashes[i]), actors[i]) for i in range(len(actors))]
                        combined.extend(new_entries)
                        combined.sort(key=lambda pair: pair[0])
                        doc["Hashes"] = oead.byml.Array([oead.U32(h) for h, _ in combined])
                        doc["Actors"] = oead.byml.Array([a for _, a in combined])
                    out_ai.parent.mkdir(parents=True, exist_ok=True)
                    out_ai.write_bytes(_wrap_yaz0(bytes(oead.byml.to_binary(doc, False, 2)), True if not out_ai.is_file() else was_yaz0))
                    warnings.append(
                        f"Merged BCML 2.x logs/actorinfo.yml onto Switch ActorInfo ({patched_n} updated, {added_n} added)."
                    )
        except Exception as exc:
            warnings.append(f"BCML 2.x actorinfo.yml merge warning: {exc}")

    # 3. Deep AAMP / BYML merges (logs/deepmerge.yml)
    dm_log = logs_dir / "deepmerge.yml"
    if dm_log.is_file():
        try:
            dm_data = _load_bcml_yaml(dm_log.read_text(encoding="utf-8", errors="replace"))
            if isinstance(dm_data, dict) and dm_data:
                # Group by outer container file so each SARC is loaded & written once
                grouped: dict[tuple[bool, str], list[tuple[str | None, Any]]] = {}
                for raw_key, patch_val in dm_data.items():
                    key_str = str(raw_key).replace("\\", "/")
                    if "//" in key_str:
                        outer_raw, inner = key_str.split("//", 1)
                        is_dlc, outer_rel = _normalize_bcml2_rel(outer_raw)
                        grouped.setdefault((is_dlc, outer_rel), []).append((inner, patch_val))
                    else:
                        is_dlc, outer_rel = _normalize_bcml2_rel(key_str)
                        grouped.setdefault((is_dlc, outer_rel), []).append((None, patch_val))

                dm_applied = 0
                for (is_dlc, outer_rel), ops in grouped.items():
                    out_p = _out_file_path(out_stage, is_dlc, outer_rel, dlc_tid)
                    base_p = out_p if out_p.is_file() else _resolve_van_file(is_dlc, outer_rel, dst_dump, dst_dlc_dump)
                    if base_p is None or not base_p.is_file():
                        continue
                    dec, was_yaz0 = _unwrap_yaz0(base_p.read_bytes())

                    if ops[0][0] is not None and dec[:4] == b"SARC":
                        sarc = oead.Sarc(dec)
                        writer = oead.SarcWriter.from_sarc(sarc)
                        writer.set_endianness(oead.Endianness.Little)
                        sarc_changed = False
                        for inner_name, patch_val in ops:
                            if inner_name is None:
                                continue
                            f = sarc.get_file(inner_name)
                            if f is None:
                                continue
                            fdec, fyaz = _unwrap_yaz0(bytes(f.data))
                            patched_bytes = _apply_aamp_or_byml_patch(fdec, patch_val)
                            if patched_bytes is not None:
                                writer.files[inner_name] = _wrap_yaz0(patched_bytes, fyaz)
                                sarc_changed = True
                                dm_applied += 1
                        if sarc_changed:
                            out_p.parent.mkdir(parents=True, exist_ok=True)
                            _, out_sarc = writer.write()
                            out_p.write_bytes(_wrap_yaz0(bytes(out_sarc), was_yaz0))
                    else:
                        patched_bytes = _apply_aamp_or_byml_patch(dec, ops[0][1])
                        if patched_bytes is not None:
                            out_p.parent.mkdir(parents=True, exist_ok=True)
                            out_p.write_bytes(_wrap_yaz0(patched_bytes, was_yaz0))
                            dm_applied += 1

                if dm_applied:
                    warnings.append(f"Applied {dm_applied} BCML 2.x deepmerge.yml AAMP/BYML patch(es) onto Switch vanilla.")
        except Exception as exc:
            warnings.append(f"BCML 2.x deepmerge.yml merge warning: {exc}")


def _apply_aamp_or_byml_patch(dec: bytes, patch_val: Any) -> bytes | None:
    if dec[:4] == b"AAMP":
        pio = oead.aamp.ParameterIO.from_binary(dec)
        _patch_aamp_list(pio, patch_val)
        return bytes(pio.to_binary())
    if dec[:2] in {b"YB", b"BY"}:
        doc = oead.byml.from_binary(dec)
        merged = _deep_merge_byml(doc, patch_val.value if isinstance(patch_val, _TaggedValue) else patch_val)
        return bytes(oead.byml.to_binary(merged, False, 2))
    return None
