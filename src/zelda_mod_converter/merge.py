"""Three-way BYML structural merge utilities preserving native oead scalar types."""

from __future__ import annotations

from collections import Counter
from typing import Any

import oead


def oead_to_python(obj: Any) -> Any:
    """Convert oead BYML structures into plain Python primitives for inspection/diffing."""
    if isinstance(obj, (dict, oead.byml.Hash)):
        return {str(k): oead_to_python(v) for k, v in obj.items()}
    if isinstance(obj, (list, oead.byml.Array)):
        return [oead_to_python(v) for v in obj]
    if isinstance(obj, (oead.S32, oead.U32, oead.S64, oead.U64)):
        return int(obj)
    if isinstance(obj, oead.F32):
        return float(obj)
    return obj


def _is_mapping(obj: Any) -> bool:
    return isinstance(obj, (dict, oead.byml.Hash))


def _is_sequence(obj: Any) -> bool:
    return isinstance(obj, (list, oead.byml.Array))


def _is_numeric_scalar(obj: Any) -> bool:
    return isinstance(obj, (int, float, oead.F32, oead.S32, oead.U32, oead.S64, oead.U64)) and not isinstance(
        obj, bool
    )


def _is_numeric_vector(arr: Any) -> bool:
    return _is_sequence(arr) and 1 <= len(arr) <= 4 and all(_is_numeric_scalar(x) for x in arr)


def _freeze_oead(obj: Any) -> Any:
    """Convert a BYML/Python value into a canonical hashable tuple for O(1) equality/key lookup."""
    if _is_mapping(obj):
        return ("M", tuple((str(k), _freeze_oead(v)) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))))
    if _is_sequence(obj):
        return ("A", tuple(_freeze_oead(x) for x in obj))
    if isinstance(obj, bool):
        return ("B", obj)
    if isinstance(obj, (int, oead.S32, oead.U32, oead.S64, oead.U64)):
        return ("I", int(obj))
    if isinstance(obj, (float, oead.F32)):
        return ("F", float(obj))
    return ("V", type(obj).__name__, obj)


_STRICT_ARRAY_KEY_SPECS: tuple[tuple[str, ...], ...] = (
    ("HashId",),
    ("Name",),
    ("name",),
    ("DataName",),
    ("UniqueName",),
    ("Flag",),
    ("FlagName",),
    ("AreaNumber",),
    ("MessageId",),
    ("Map", "PosName"),
    ("PosName",),
    ("Evfl", "Entry"),
    ("MessageID", "SaveFlag"),
    ("MessageID", "Type", "Translate"),
    ("MessageID",),
    ("species",),
    ("series",),
    ("collaboSSQuestFlag",),
    ("Recipe", "Actors", "Tags"),
    ("Recipe", "Actors"),
    ("ID",),
    ("Id",),
    ("id",),
)

_PARTIAL_ARRAY_KEY_SPECS: tuple[tuple[str, ...], ...] = (
    ("MessageID", "SaveFlag", "Translate"),
    ("Map", "PosName", "Translate"),
    ("MessageID", "Icon", "Translate"),
)


def _extract_unique_keys(
    arr: Any, key_spec: tuple[str, ...], *, allow_partial: bool = False
) -> list[Any] | None:
    keys: list[Any] = []
    seen: set[Any] = set()
    for item in arr:
        if not _is_mapping(item):
            return None
        if allow_partial:
            vals = []
            has_any = False
            for k in key_spec:
                if k in item:
                    has_any = True
                    vals.append(_freeze_oead(item[k]))
                else:
                    vals.append(None)
            if not has_any:
                return None
            fk = tuple(vals)
        else:
            if not all(k in item for k in key_spec):
                return None
            fk = tuple(_freeze_oead(item[k]) for k in key_spec)
        if fk in seen:
            return None
        seen.add(fk)
        keys.append(fk)
    return keys


def _find_array_key_spec(base: Any, mod: Any, target: Any) -> tuple[tuple[str, ...], bool] | None:
    if not base and not mod and not target:
        return None
    for spec in _STRICT_ARRAY_KEY_SPECS:
        if (
            _extract_unique_keys(base, spec, allow_partial=False) is not None
            and _extract_unique_keys(mod, spec, allow_partial=False) is not None
            and _extract_unique_keys(target, spec, allow_partial=False) is not None
        ):
            return spec, False
    for spec in _PARTIAL_ARRAY_KEY_SPECS:
        if (
            _extract_unique_keys(base, spec, allow_partial=True) is not None
            and _extract_unique_keys(mod, spec, allow_partial=True) is not None
            and _extract_unique_keys(target, spec, allow_partial=True) is not None
        ):
            return spec, True
    return None


def _wrap_array(items: list[Any], *originals: Any) -> Any:
    if any(isinstance(orig, oead.byml.Array) for orig in originals):
        return oead.byml.Array(items)
    return items


def _three_way_merge_array(base: Any, mod: Any, target: Any) -> tuple[Any, list[str]]:
    """3-way merge two BYML/Python arrays relative to base (keyed-hash, single-hash, or multiset diff)."""
    if _oead_equal(mod, base):
        return _clone_oead(target), []
    if _oead_equal(target, base):
        return _clone_oead(mod), []

    # Never set-diff merge small numeric vectors (e.g. [x, y, z] Translate/Rotate/Scale/Color)
    if _is_numeric_vector(base) and _is_numeric_vector(mod) and _is_numeric_vector(target):
        return _clone_oead(mod), ["vector conflict (mod edit applied over target change)"]

    # Single-element mapping array (e.g. StatusEffectList.sbyml root) -> recurse into element 0
    if (
        len(base) == 1
        and len(mod) == 1
        and len(target) == 1
        and _is_mapping(base[0])
        and _is_mapping(mod[0])
        and _is_mapping(target[0])
    ):
        sub_merged, sub_conflicts = three_way_merge(base[0], mod[0], target[0])
        return _wrap_array([sub_merged], base, mod, target), [f"[0].{c}" for c in sub_conflicts]

    # Fixed-length positional mapping arrays:
    # 1. Disjoint per-index schema dicts (e.g. StatusEffectList entries [{'special': ...}, {'values': [...]}])
    # 2. Indexed scalar-value tables (e.g. level arrays [{'val': 1.2}, {'val': 1.3}, {'val': 1.5}])
    if (
        len(base) >= 2
        and len(base) == len(mod) == len(target)
        and all(_is_mapping(x) for x in base)
        and all(_is_mapping(x) for x in mod)
        and all(_is_mapping(x) for x in target)
    ):
        base_key_sets = [frozenset(str(k) for k in item.keys()) for item in base]
        mod_key_sets = [frozenset(str(k) for k in item.keys()) for item in mod]
        target_key_sets = [frozenset(str(k) for k in item.keys()) for item in target]
        is_positional_schema = (
            base_key_sets == mod_key_sets == target_key_sets
            and len(set(base_key_sets)) == len(base_key_sets)
        )
        is_indexed_scalar_table = (
            not is_positional_schema
            and len(set(base_key_sets)) == 1
            and len(base_key_sets[0]) == 1
            and base_key_sets == mod_key_sets == target_key_sets
            and next(iter(base_key_sets[0])) in {"val", "value", "Value"}
            and all(not _is_mapping(next(iter(item.values()))) and not _is_sequence(next(iter(item.values()))) for item in base)
        )
        if is_positional_schema or is_indexed_scalar_table:
            out_items: list[Any] = []
            conflicts: list[str] = []
            for idx, (b_el, m_el, t_el) in enumerate(zip(base, mod, target)):
                sub_merged, sub_conflicts = three_way_merge(b_el, m_el, t_el)
                out_items.append(sub_merged)
                conflicts.extend(f"[{idx}].{c}" for c in sub_conflicts)
            return _wrap_array(out_items, base, mod, target), conflicts

    # Keyed-Hash array (e.g. QuestProduct, ResidentActors, AreaData, StartPos, LocationMarker, Tips)
    found_spec = _find_array_key_spec(base, mod, target)
    if found_spec is not None:
        key_spec, allow_partial = found_spec
        base_keys = _extract_unique_keys(base, key_spec, allow_partial=allow_partial) or []
        mod_keys = _extract_unique_keys(mod, key_spec, allow_partial=allow_partial) or []
        target_keys = _extract_unique_keys(target, key_spec, allow_partial=allow_partial) or []

        base_map = dict(zip(base_keys, base))
        mod_map = dict(zip(mod_keys, mod))
        merged_map: dict[Any, Any] = {k: _clone_oead(v) for k, v in zip(target_keys, target)}
        conflicts: list[str] = []

        # Explicit deletions relative to base
        for k, b_val in base_map.items():
            if k not in mod_map and k in merged_map and _oead_equal(merged_map[k], b_val):
                del merged_map[k]

        # Additions and modifications relative to base
        for k, m_val in mod_map.items():
            if k not in base_map:
                if k not in merged_map or _oead_equal(merged_map[k], m_val):
                    merged_map[k] = _clone_oead(m_val)
                else:
                    merged_map[k] = _clone_oead(m_val)
                    conflicts.append(f"Added array entry {k!r} already exists in target with different value")
            elif not _oead_equal(m_val, base_map[k]):
                if k not in merged_map:
                    merged_map[k] = _clone_oead(m_val)
                elif _oead_equal(merged_map[k], base_map[k]):
                    merged_map[k] = _clone_oead(m_val)
                else:
                    sub_merged, sub_conflicts = three_way_merge(base_map[k], m_val, merged_map[k])
                    merged_map[k] = sub_merged
                    conflicts.extend(sub_conflicts)

        return _wrap_array(list(merged_map.values()), base, mod, target), conflicts

    # Keyless array (e.g. NonAutoGenArea, NonAutoPlacement, RoadNpcRestStation, EventInfo subfile/child):
    # Apply multiset additions & deletions relative to base while preserving target's edits/additions.
    base_frozen = [_freeze_oead(x) for x in base]
    mod_frozen = [_freeze_oead(x) for x in mod]
    target_frozen = [_freeze_oead(x) for x in target]

    base_counts = Counter(base_frozen)
    mod_counts = Counter(mod_frozen)

    # Track how many occurrences of each deleted base item to remove from target
    to_remove: Counter[Any] = Counter()
    for fk, b_cnt in base_counts.items():
        m_cnt = mod_counts.get(fk, 0)
        if m_cnt < b_cnt:
            to_remove[fk] = b_cnt - m_cnt

    result_items: list[Any] = []
    result_counts: Counter[Any] = Counter()
    for item, fk in zip(target, target_frozen):
        if to_remove.get(fk, 0) > 0:
            to_remove[fk] -= 1
            continue
        result_items.append(_clone_oead(item))
        result_counts[fk] += 1

    # Append items added by mod (excess over base_counts) that aren't already satisfied in result
    added_needed: Counter[Any] = Counter()
    for fk, m_cnt in mod_counts.items():
        b_cnt = base_counts.get(fk, 0)
        if m_cnt > b_cnt:
            desired = max(result_counts.get(fk, 0), m_cnt)
            if desired > result_counts.get(fk, 0):
                added_needed[fk] = desired - result_counts.get(fk, 0)

    for item, fk in zip(mod, mod_frozen):
        if added_needed.get(fk, 0) > 0:
            result_items.append(_clone_oead(item))
            added_needed[fk] -= 1

    return _wrap_array(result_items, base, mod, target), []


def _oead_equal(a: Any, b: Any) -> bool:
    """Compare two BYML values structurally (works across oead Hash/Array/scalars and Python types)."""
    if type(a) is type(b) and not isinstance(a, (dict, list, oead.byml.Hash, oead.byml.Array)):
        return bool(a == b)
    if _is_mapping(a) and _is_mapping(b):
        if len(a) != len(b):
            return False
        for k, v in a.items():
            if k not in b or not _oead_equal(v, b[k]):
                return False
        return True
    if _is_sequence(a) and _is_sequence(b):
        if len(a) != len(b):
            return False
        return all(_oead_equal(x, y) for x, y in zip(a, b))
    return oead_to_python(a) == oead_to_python(b)


def _clone_oead(obj: Any) -> Any:
    """Deep-copy an oead BYML node (or Python dict/list) while preserving exact scalar types."""
    if isinstance(obj, oead.byml.Hash):
        out = oead.byml.Hash()
        for k, v in obj.items():
            out[k] = _clone_oead(v)
        return out
    if isinstance(obj, dict):
        return {k: _clone_oead(v) for k, v in obj.items()}
    if isinstance(obj, oead.byml.Array):
        return oead.byml.Array([_clone_oead(v) for v in obj])
    if isinstance(obj, list):
        return [_clone_oead(v) for v in obj]
    return obj


def three_way_merge(base: Any, mod: Any, target: Any) -> tuple[Any, list[str]]:
    """Apply differences from base->mod onto target, preserving exact oead BYML scalar types."""
    if _is_mapping(base) and _is_mapping(mod) and _is_mapping(target):
        merged = _clone_oead(target)
        conflicts: list[str] = []

        base_keys = set(base.keys())
        mod_keys = set(mod.keys())

        # Keys deleted by mod
        for key in base_keys - mod_keys:
            if key in target:
                if _oead_equal(target[key], base[key]):
                    del merged[key]
                else:
                    conflicts.append(f"Deleted key '{key}' was modified in target version")

        # Keys added or changed by mod
        for key, mod_val in mod.items():
            if key not in base:
                if key not in target or _oead_equal(target[key], mod_val):
                    merged[key] = _clone_oead(mod_val)
                else:
                    merged[key] = _clone_oead(mod_val)
                    conflicts.append(f"Added key '{key}' already exists in target with different value")
            elif not _oead_equal(mod_val, base[key]):
                if key not in target:
                    merged[key] = _clone_oead(mod_val)
                    conflicts.append(f"Modified key '{key}' does not exist in target version")
                elif _oead_equal(target[key], base[key]):
                    merged[key] = _clone_oead(mod_val)
                else:
                    sub_merged, sub_conflicts = three_way_merge(base[key], mod_val, target[key])
                    merged[key] = sub_merged
                    conflicts.extend(f"{key}.{c}" for c in sub_conflicts)

        return merged, conflicts

    if _is_sequence(base) and _is_sequence(mod) and _is_sequence(target):
        return _three_way_merge_array(base, mod, target)

    if _oead_equal(mod, base):
        return _clone_oead(target), []
    if _oead_equal(target, base):
        return _clone_oead(mod), []
    return _clone_oead(mod), ["value conflict (mod edit applied over target change)"]
