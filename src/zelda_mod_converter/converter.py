"""Deterministic mod converter for BotW (Wii U <-> Switch / version) and TotK."""

from __future__ import annotations

import io
import shutil
import struct
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import oead
import rstb
import yaml
import zstandard

from .audio_cfg import convert_audio_cfg_bytes, is_audio_cfg_big_endian
from .bcml2 import apply_bcml2_logs, is_bcml2_bnp
from .bfres_bridge import (
    LANG_MIRROR_PAIRS,
    bcml_available,
    convert_wiiu_assets_in_tree,
    convert_wiiu_bnp,
    convert_wiiu_bnp_layers,
    deploy_ukmm_mod_to_switch,
    is_ukmm_mod,
    merge_switch_bnp,
    merge_switch_bnps,
    ubotw_available,
    ukmm_available,
)
from .bfres_fix import repair_switch_bfres_tree
from .classifier import classify_file, detect_game_and_platform
from .code_patch import translate_cemu_patches_to_switch_pchtxt
from .config import load_dumps_config
from .emulators import (
    BOTW_BASE_TID,
    BOTW_DLC_TID,
    TITLE_IDS,
    find_emulator_mod_dir,
    install_zip_to_emulator,
)
from .layout import (
    convert_layout_bytes,
    find_missing_vanilla_bflyt_symbols,
    is_layout_big_endian,
    repair_switch_bflyt_tev_modes,
)
from .merge import three_way_merge
from .models import Endianness, FileCategory, Game, Platform
from .msbt import (
    BECO_MAGIC_BE,
    BECO_MAGIC_LE,
    MSBT_MAGIC,
    convert_animal_unit_speed_bytes,
    convert_beco_bytes,
    convert_msbt_bytes,
    detect_animal_unit_speed_be,
)
from .ptcl import convert_eftb_to_vfxb, find_matching_vanilla_vfxb, is_eftb, is_vfxb, load_donor_vfxb_from_dump
from .totk import TotkZstdContext, rebuild_totk_restbl
from .unpacker import stage_mod, unwrap_nested_archive
from .validator import validate_output_tree
from .xlnk import convert_xlnk_bytes, is_xlnk_big_endian

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
YAZ0_MAGIC = b"Yaz0"

# Presets exposed to CLI and Desktop GUI
VERSION_PRESETS: dict[str, tuple[Game, Platform, str]] = {
    "botw_wiiu_1.5.0": (Game.BOTW, Platform.WIIU, "1.5.0"),
    "botw_switch_1.5.0": (Game.BOTW, Platform.SWITCH, "1.5.0"),
    "botw_switch_1.6.0": (Game.BOTW, Platform.SWITCH, "1.6.0"),
    "botw_switch_1.9.0": (Game.BOTW, Platform.SWITCH, "1.9.0"),
    "totk_switch_1.0.0": (Game.TOTK, Platform.SWITCH, "1.0.0"),
    "totk_switch_1.1.0": (Game.TOTK, Platform.SWITCH, "1.1.0"),
    "totk_switch_1.1.1": (Game.TOTK, Platform.SWITCH, "1.1.1"),
    "totk_switch_1.1.2": (Game.TOTK, Platform.SWITCH, "1.1.2"),
    "totk_switch_1.2.0": (Game.TOTK, Platform.SWITCH, "1.2.0"),
    "totk_switch_1.2.1": (Game.TOTK, Platform.SWITCH, "1.2.1"),
    "totk_switch_1.4.0": (Game.TOTK, Platform.SWITCH, "1.4.0"),
}


BNP_SKIP_ROOTS = {"logs", "patches", "aoc", "content"}
BNP_SKIP_NAMES = {"info.json", "meta.yml", "rules.txt", "thumbnail.png", "thumbnail.jpg"}


def find_eden_load_dir(game: Game) -> Path | None:
    """Locate Eden's mod load directory for BotW or TotK (backward-compatible helper)."""
    return find_emulator_mod_dir("eden", game)


def install_zip_to_eden(zip_path: Path, game: Game, mod_name: str | None = None) -> Path:
    """Extract a converted mod .zip directly into Eden's mod folder (backward-compatible helper)."""
    load_dir = find_eden_load_dir(game)
    if load_dir is None:
        raise FileNotFoundError(
            f"Could not find Eden load directory for {game.value} (~/.local/share/eden/load/)."
        )
    # Derive base_dir (parent of load/) so monkeypatching find_eden_load_dir in tests works seamlessly
    base_dir = load_dir.parent.parent
    _, dest = install_zip_to_emulator(
        zip_path,
        game=game,
        platform=Platform.SWITCH,
        emulator_id="eden",
        mod_name=mod_name,
        custom_base_dir=base_dir,
    )
    return dest


@dataclass(slots=True)
class ConversionTarget:
    game: Game
    platform: Platform
    version: str

    @classmethod
    def parse(cls, spec: str) -> ConversionTarget:
        key = spec.strip().lower()
        if key in VERSION_PRESETS:
            g, p, v = VERSION_PRESETS[key]
            return cls(game=g, platform=p, version=v)
        parts = key.split(":")
        if len(parts) != 3:
            raise ValueError(
                f"Invalid target spec '{spec}'. Use a preset like 'botw_switch_1.9.0' or 'game:platform:version'."
            )
        return cls(game=Game(parts[0]), platform=Platform(parts[1]), version=parts[2])


@dataclass(slots=True)
class ConversionResult:
    source_path: str
    output_zip_path: str
    source_game: str
    source_platform: str
    source_version: str
    target_game: str
    target_platform: str
    target_version: str
    converted_files: int = 0
    copied_files: int = 0
    skipped_code_files: int = 0
    merged_3way_files: int = 0
    validation_passed: bool = True
    validation_issues: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class BatchItemResult:
    source_path: str
    ok: bool
    result: ConversionResult | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "ok": self.ok,
            "result": self.result.to_dict() if self.result is not None else None,
            "error": self.error,
        }


@dataclass(slots=True)
class BatchConversionResult:
    total: int
    succeeded: int
    failed: int
    cancelled: bool = False
    items: list[BatchItemResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "cancelled": self.cancelled,
            "items": [item.to_dict() for item in self.items],
        }


def _find_dump_root(dumps_cfg: dict[str, Any], game: Game, platform: Platform, version: str) -> Path | None:
    node = dumps_cfg.get(game.value, {}).get(platform.value, {}).get(version, {})
    raw = node.get("romfs") or node.get("content") or ""
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.exists() else None


def _find_any_dump_root(dumps_cfg: dict[str, Any], game: Game, platform: Platform) -> Path | None:
    """Return any existing configured dump for (game, platform) — used for ZsDic fallback."""
    versions = dumps_cfg.get(game.value, {}).get(platform.value, {})
    if not isinstance(versions, dict):
        return None
    for node in versions.values():
        if not isinstance(node, dict):
            continue
        raw = node.get("romfs") or node.get("content") or ""
        if raw:
            p = Path(raw).expanduser()
            if p.exists():
                return p
    return None


def _find_dlc_dump_root(
    dumps_cfg: dict[str, Any],
    game: Game,
    platform: Platform,
    version: str,
    base_dump: Path | None,
) -> Path | None:
    """Resolve BotW Switch DLC (01007EF00011F001) dump romfs if configured or adjacent to base dump."""
    if game != Game.BOTW or platform != Platform.SWITCH:
        return None
    entry = dumps_cfg.get(game.value, {}).get(platform.value, {}).get(version, {})
    if isinstance(entry, dict):
        dlc_val = entry.get("dlc_romfs")
        if dlc_val:
            p = Path(str(dlc_val)).expanduser()
            if p.exists():
                return p
    if base_dump is not None:
        # Check sibling folders like dump/01007EF00011F001/romfs or dump/*/01007EF00011F001/romfs
        dump_parent = base_dump.parent.parent
        if dump_parent.is_dir():
            direct = dump_parent / BOTW_DLC_TID / "romfs"
            if direct.is_dir():
                return direct
            for child in sorted(dump_parent.iterdir()):
                if child.is_dir():
                    cand = child / BOTW_DLC_TID / "romfs"
                    if cand.is_dir():
                        return cand
    return None


_BOTW_ROMFS_TOP_DIRS: dict[str, str] = {
    "actor": "Actor",
    "awareness": "Awareness",
    "camera": "Camera",
    "chemical": "Chemical",
    "cooking": "Cooking",
    "demo": "Demo",
    "ecosystem": "Ecosystem",
    "effect": "Effect",
    "env": "Env",
    "event": "Event",
    "font": "Font",
    "game": "Game",
    "gamedata": "GameData",
    "layout": "Layout",
    "map": "Map",
    "message": "Message",
    "mii": "Mii",
    "model": "Model",
    "movie": "Movie",
    "navmesh": "NavMesh",
    "pack": "Pack",
    "physics": "Physics",
    "quest": "Quest",
    "shader": "Shader",
    "sound": "Sound",
    "system": "System",
    "terrain": "Terrain",
    "tips": "Tips",
    "ui": "UI",
    "voice": "Voice",
}

_BOTW_ROMFS_SUBDIRS: dict[tuple[str, str], str] = {
    ("Actor", "pack"): "Pack",
    ("Actor", "generalparamlist"): "GeneralParamList",
    ("Actor", "actorlink"): "ActorLink",
    ("Actor", "modelList".lower()): "ModelList",
    ("Actor", "physics"): "Physics",
    ("Actor", "droptable"): "DropTable",
    ("Actor", "shopdata"): "ShopData",
    ("Actor", "damageparam"): "DamageParam",
    ("Actor", "ai"): "AI",
    ("Actor", "aslist"): "ASList",
    ("Actor", "as"): "AS",
    ("Map", "mainfield"): "MainField",
    ("Map", "cdungeon"): "CDungeon",
    ("Map", "aocfield"): "AocField",
    ("System", "resource"): "Resource",
    ("Sound", "resource"): "Resource",
    ("Sound", "resourcelist"): "ResourceList",
    ("UI", "stockitem"): "StockItem",
    ("UI", "picturebook"): "PictureBook",
    ("UI", "staffroll"): "StaffRoll",
}


def canonicalize_botw_switch_romfs_rel(rel_under_romfs: str) -> str:
    """Fix Windows/Wii U lowercase BotW folder names (e.g. model/ -> Model/) for case-sensitive Switch romfs."""
    parts = list(Path(rel_under_romfs).parts)
    if len(parts) >= 2:
        fixed0 = _BOTW_ROMFS_TOP_DIRS.get(parts[0].lower())
        if fixed0 is not None:
            parts[0] = fixed0
        if len(parts) >= 3:
            fixed1 = _BOTW_ROMFS_SUBDIRS.get((parts[0], parts[1].lower()))
            if fixed1 is not None:
                parts[1] = fixed1
    return Path(*parts).as_posix()


def _remap_rel_path(rel_path: str, src_platform: Platform, dst_platform: Platform) -> str:
    """Normalize root directory names across Wii U (content/, aoc/0010/) and Switch (romfs/, dlc/)."""
    parts = list(Path(rel_path).parts)
    if not parts:
        return rel_path

    # BCML Switch .bnp layout: <titleid>/romfs/... (base game) and <dlc titleid>/romfs/...
    if parts[0] == BOTW_BASE_TID:
        remapped = Path(*parts[1:]).as_posix()
        if dst_platform == Platform.SWITCH and len(parts) >= 3 and parts[1].lower() == "romfs":
            return f"romfs/{canonicalize_botw_switch_romfs_rel(Path(*parts[2:]).as_posix())}"
        return remapped
    if parts[0] == BOTW_DLC_TID:
        if dst_platform == Platform.SWITCH and len(parts) >= 3 and parts[1].lower() == "romfs":
            return f"dlc/{BOTW_DLC_TID}/romfs/{canonicalize_botw_switch_romfs_rel(Path(*parts[2:]).as_posix())}"
        return Path("dlc", *parts).as_posix()

    # Strip leading single wrapper folder (e.g. "MyMod/content/..." or "MyMod/aoc/0010/...")
    if len(parts) >= 2 and parts[0].lower() not in {"romfs", "content", "exefs", "code", "meta", "aoc", "dlc"}:
        if parts[1].lower() in {"romfs", "content", "exefs", "aoc"}:
            parts = parts[1:]

    root = parts[0].lower()
    if src_platform == Platform.WIIU and dst_platform == Platform.SWITCH:
        if root == "aoc":
            # Raw Wii U Cemu DLC layout: aoc/0010/<rest> -> dlc/01007EF00011F001/romfs/<rest>
            rest = parts[2:] if len(parts) >= 2 and parts[1] == "0010" else parts[1:]
            sub = canonicalize_botw_switch_romfs_rel(Path(*rest).as_posix()) if rest else ""
            return f"dlc/{BOTW_DLC_TID}/romfs/{sub}" if sub else f"dlc/{BOTW_DLC_TID}/romfs"
        if root == "content":
            parts[0] = "romfs"
        elif root not in {"romfs", "exefs", "dlc"} and not parts[0].endswith(".txt"):
            parts.insert(0, "romfs")
    elif src_platform == Platform.SWITCH and dst_platform == Platform.WIIU:
        if root == "dlc":
            # Switch DLC layout: dlc/01007EF00011F001/romfs/<rest> -> aoc/0010/<rest>
            rest = parts[3:] if len(parts) >= 3 and parts[2].lower() == "romfs" else parts[1:]
            return Path("aoc", "0010", *rest).as_posix()
        if root == "romfs":
            parts[0] = "content"
        elif root not in {"content", "aoc"}:
            parts.insert(0, "content")

    if dst_platform == Platform.SWITCH and parts:
        if parts[0].lower() == "romfs" and len(parts) >= 2:
            return f"romfs/{canonicalize_botw_switch_romfs_rel(Path(*parts[1:]).as_posix())}"
        if parts[0].lower() == "dlc" and len(parts) >= 4 and parts[2].lower() == "romfs":
            return f"dlc/{parts[1]}/romfs/{canonicalize_botw_switch_romfs_rel(Path(*parts[3:]).as_posix())}"

    return Path(*parts).as_posix()


def _is_unconverted_wiiu_crash_binary(raw: bytes) -> str | None:
    """Return a reason if raw bytes are a Wii U-only binary that crashes Switch BotW."""
    if raw.startswith(b"EFTB"):
        return "Wii U EFTB effect binary"
    if raw.startswith(b"W\xe0\xe0W\x10\xc0\xc0\x10") and len(raw) >= 20 and raw[16] == 4:
        return "Wii U 32-bit BE Havok binary"
    return None


def _swap_blal_be_to_le(data: bytes) -> bytes:
    """Convert a Wii U Big-Endian BLAL (LoopAssetList) binary to Switch Little-Endian."""
    out = bytearray(b"BLAL\xff\xfe")
    out += data[6:8]
    for off in range(8, len(data) - (len(data) - 8) % 4, 4):
        val = struct.unpack_from(">I", data, off)[0]
        out += struct.pack("<I", val)
    return bytes(out)


def _is_wiiu_hardware_only_entry(name: str) -> bool:
    """Return True for Wii U GX2/Cafe hardware-only shader or terrain files incompatible with Switch."""
    low = name.lower()
    return low.endswith((".gsh", ".bgsh")) or "cafe_cafe_gx2" in low


def _bas_find_graph_issues(pio: oead.aamp.ParameterIO) -> list[str]:
    """Check a BotW .bas AAMP animation sequence graph for cycles, missing elements, or out-of-range children."""
    elems = pio.lists.get("Elements")
    if elems is None:
        return []
    n = len(elems.lists)
    if n == 0:
        return []
    adj: dict[int, list[int]] = {}
    issues: list[str] = []
    for i in range(n):
        el = elems.lists.get(f"Element{i}")
        if el is None:
            issues.append(f"missing Element{i} (total={n})")
            continue
        ch = el.objects.get("Children")
        kids: list[int] = []
        if ch is not None:
            for p in ch.params.values():
                if isinstance(p.v, int) and not isinstance(p.v, bool):
                    kids.append(int(p.v))
        adj[i] = kids
    if issues:
        return issues

    state: dict[int, int] = {}

    def _dfs(u: int, path: list[int]) -> bool:
        state[u] = 1
        for v in adj.get(u, []):
            if v < 0 or v >= n:
                issues.append(f"out-of-range child {u}->{v} (n={n})")
                return True
            st = state.get(v, 0)
            if st == 1:
                issues.append(f"cycle {path + [v]}")
                return True
            if st == 0 and _dfs(v, path + [v]):
                return True
        state[u] = 2
        return False

    for i in range(n):
        if state.get(i, 0) == 0:
            if _dfs(i, [i]):
                break
    return issues


def _repair_bas_bytes(
    raw: bytes,
    vanilla_raw: bytes | None = None,
) -> tuple[bytes, bool, str | None]:
    """Repair cycles or out-of-range Child indices in a BotW .bas AAMP file without breaking arity."""
    try:
        dec, comp = _unwrap_compression(raw)
    except Exception:
        return raw, False, None
    if dec[:4] != b"AAMP":
        return raw, False, None
    try:
        pio = oead.aamp.ParameterIO.from_binary(dec)
    except Exception:
        return raw, False, None

    if not _bas_find_graph_issues(pio):
        return raw, False, None

    elems = pio.lists.get("Elements")
    if elems is None:
        return raw, False, None
    n = len(elems.lists)
    if any(elems.lists.get(f"Element{i}") is None for i in range(n)):
        if vanilla_raw is not None:
            return vanilla_raw, True, "Replaced structurally broken .bas with Switch vanilla"
        return raw, False, None

    referenced: set[int] = {0}
    leaf_nodes: list[int] = []
    for i in range(n):
        el = elems.lists[f"Element{i}"]
        ch = el.objects.get("Children")
        kids = [int(p.v) for p in ch.params.values() if isinstance(p.v, int) and not isinstance(p.v, bool)] if ch else []
        referenced.update(k for k in kids if 0 <= k < n)
        if not kids:
            leaf_nodes.append(i)

    fixed_edges = 0

    # Pass 1: repair classic author off-by-one self-loops (u -> u when u+1 is an unreferenced leaf)
    for u in range(n):
        el = elems.lists[f"Element{u}"]
        ch = el.objects.get("Children")
        if ch is None:
            continue
        for k in list(ch.params.keys()):
            p = ch.params[k]
            if isinstance(p.v, int) and not isinstance(p.v, bool) and int(p.v) == u:
                cand = u + 1
                if cand < n and cand not in referenced and cand in leaf_nodes:
                    ch.params[k] = oead.aamp.Parameter(oead.S32(cand))
                    referenced.add(cand)
                    fixed_edges += 1

    # Pass 2: break any remaining DFS back-edges or out-of-range child indices while preserving Children arity
    def _reaches(start: int, target: int) -> bool:
        seen: set[int] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur == target:
                return True
            if cur in seen or cur < 0 or cur >= n:
                continue
            seen.add(cur)
            ch_c = elems.lists[f"Element{cur}"].objects.get("Children")
            if ch_c is not None:
                for p_c in ch_c.params.values():
                    if isinstance(p_c.v, int) and not isinstance(p_c.v, bool):
                        stack.append(int(p_c.v))
        return False

    state: dict[int, int] = {}

    def _fix_dfs(u: int) -> None:
        nonlocal fixed_edges
        state[u] = 1
        el = elems.lists[f"Element{u}"]
        ch = el.objects.get("Children")
        if ch is not None:
            keys = list(ch.params.keys())
            for k in keys:
                p = ch.params[k]
                if not (isinstance(p.v, int) and not isinstance(p.v, bool)):
                    continue
                v = int(p.v)
                bad = v < 0 or v >= n or state.get(v, 0) == 1
                if bad:
                    replacement: int | None = None
                    # 1) Unreferenced leaf right after u or anywhere in Elements
                    for cand in ([u + 1] if (u + 1 < n and u + 1 in leaf_nodes) else []) + [
                        lf for lf in leaf_nodes if lf not in referenced
                    ]:
                        if cand != u and state.get(cand, 0) != 1 and not _reaches(cand, u):
                            replacement = cand
                            referenced.add(cand)
                            break
                    # 2) Valid non-cyclic sibling on the same node
                    if replacement is None:
                        for sk in keys:
                            sp = ch.params[sk]
                            if isinstance(sp.v, int) and not isinstance(sp.v, bool):
                                sv = int(sp.v)
                                if 0 <= sv < n and sv != u and state.get(sv, 0) != 1 and not _reaches(sv, u):
                                    replacement = sv
                                    break
                    # 3) Any valid leaf node in Elements
                    if replacement is None:
                        for lf in leaf_nodes:
                            if lf != u and state.get(lf, 0) != 1:
                                replacement = lf
                                break
                    if replacement is not None:
                        ch.params[k] = oead.aamp.Parameter(oead.S32(replacement))
                        fixed_edges += 1
                        v = replacement
                if 0 <= v < n and state.get(v, 0) == 0:
                    _fix_dfs(v)
        state[u] = 2

    for i in range(n):
        if state.get(i, 0) == 0:
            _fix_dfs(i)

    if not _bas_find_graph_issues(pio):
        out_bin = bytes(pio.to_binary())
        return _wrap_compression(out_bin, comp), True, f"Repaired {fixed_edges} cyclic/invalid .bas edge(s)"

    if vanilla_raw is not None:
        return vanilla_raw, True, "Replaced irreparable cyclic .bas with Switch vanilla"
    return raw, False, None


def _sanitize_switch_sarc(
    raw_sarc: bytes,
    vanilla_sarc_bytes: bytes | None,
    warnings: list[str],
    rel_path: str,
    *,
    restore_missing_vanilla: bool = False,
    mod_romfs_root: Path | None = None,
    donor_vfxb: bytes | None = None,
    depth: int = 0,
) -> tuple[bytes, bool]:
    """Convert or sanitize Wii U leftovers inside Switch SARCs (BLAL/AGST/AATN/AROC/AACL/XLNK/
    BFLYT/BFLAN/EFTB->VFXB/Havok/GX2 shaders) and optionally restore Switch-required vanilla files."""
    ms = oead.Sarc(raw_sarc)
    vfiles: dict[str, bytes] = {}
    if vanilla_sarc_bytes:
        try:
            vs = oead.Sarc(vanilla_sarc_bytes)
            vfiles = {f.name: bytes(f.data) for f in vs.get_files()}
        except Exception:
            vfiles = {}

    writer = oead.SarcWriter.from_sarc(ms)
    writer.set_endianness(oead.Endianness.Little)
    writer.files.clear()
    changed = False

    for f in ms.get_files():
        if _is_wiiu_hardware_only_entry(f.name):
            warnings.append(f"Removed Wii U GX2 hardware entry: {rel_path}/{f.name}")
            changed = True
            continue
        # Wii U BootUp.sblarc does not exist in Switch Bootup.pack and contains BE layouts
        if f.name == "Layout/BootUp.sblarc" and vfiles and f.name not in vfiles:
            warnings.append(f"Removed Wii U-only BootUp.sblarc: {rel_path}/{f.name}")
            changed = True
            continue

        orig = bytes(f.data)
        try:
            dec, comp = _unwrap_compression(orig)
        except Exception:
            writer.files[f.name] = orig
            continue

        if dec[:6] == b"BLAL\xfe\xff":
            writer.files[f.name] = _wrap_compression(_swap_blal_be_to_le(dec), comp)
            warnings.append(f"Converted Big-Endian BLAL to Switch LE: {rel_path}/{f.name}")
            changed = True
        elif dec[:8] == MSBT_MAGIC:
            conv_msbt = convert_msbt_bytes(dec, dst_big_endian=False) if dec[8:10] == b"\xfe\xff" else dec
            van_raw_m = vfiles.get(f.name) if vfiles else None
            if van_raw_m is not None:
                try:
                    from .msbt_merge import merge_msbt_bytes

                    van_dec_m, _ = _unwrap_compression(van_raw_m)
                    merged_m = merge_msbt_bytes([conv_msbt], van_dec_m)
                    if merged_m != conv_msbt:
                        conv_msbt = merged_m
                except Exception:
                    pass
            if conv_msbt != dec:
                writer.files[f.name] = _wrap_compression(conv_msbt, comp)
                changed = True
            else:
                writer.files[f.name] = orig
        elif dec[:4] == BECO_MAGIC_BE:
            writer.files[f.name] = _wrap_compression(convert_beco_bytes(dec, dst_big_endian=False), comp)
            warnings.append(f"Converted Big-Endian Ecosystem (.sbeco) to Switch LE: {rel_path}/{f.name}")
            changed = True
        elif f.name.lower().endswith("animalunitspeed.bin") and detect_animal_unit_speed_be(dec) is True:
            writer.files[f.name] = _wrap_compression(
                convert_animal_unit_speed_bytes(dec, dst_big_endian=False), comp
            )
            warnings.append(f"Converted Big-Endian AnimalUnitSpeed.bin to Switch LE: {rel_path}/{f.name}")
            changed = True
        elif is_audio_cfg_big_endian(dec) is True:
            try:
                conv_ac = convert_audio_cfg_bytes(dec, dst_big_endian=False)
                writer.files[f.name] = _wrap_compression(conv_ac, comp)
                changed = True
            except Exception:
                if f.name in vfiles:
                    writer.files[f.name] = vfiles[f.name]
                    changed = True
        elif dec[:4] == b"XLNK" and (
            is_xlnk_big_endian(dec) is True or (len(dec) >= 10 and dec[8:10] == b"\x00\x00")
        ):
            converted_xlnk = False
            if is_xlnk_big_endian(dec) is True:
                try:
                    conv_x = convert_xlnk_bytes(dec, dst_big_endian=False)
                    writer.files[f.name] = _wrap_compression(conv_x, comp)
                    warnings.append(f"Converted Big-Endian XLNK to Switch LE: {rel_path}/{f.name}")
                    converted_xlnk = True
                    changed = True
                except Exception:
                    converted_xlnk = False
            if not converted_xlnk and f.name in vfiles:
                writer.files[f.name] = vfiles[f.name]
                warnings.append(f"Replaced Big-Endian XLNK with Switch LE vanilla: {rel_path}/{f.name}")
                changed = True
            elif not converted_xlnk:
                writer.files[f.name] = orig
        elif (
            f.name in vfiles
            and (
                dec[:4] == b"XLNK"
                or (f.name.lower().endswith(".bars") and "m_ui" in Path(f.name).name.lower())
            )
            and orig != vfiles[f.name]
        ):
            # Guard against older Switch 1.5.0 XLNK DBs (ELink2DB/SLink2DB) or M_UI*.bars downgrading
            # newer 1.8.0/1.9.0 target tables that have significantly more entries.
            try:
                v_dec_bin, _ = _unwrap_compression(vfiles[f.name])
            except Exception:
                v_dec_bin = b""
            if v_dec_bin and len(dec) < int(len(v_dec_bin) * 0.85):
                writer.files[f.name] = vfiles[f.name]
                warnings.append(
                    f"Restored target vanilla {f.name} in {rel_path} (older mod binary was {len(dec)}B vs vanilla {len(v_dec_bin)}B)"
                )
                changed = True
            else:
                writer.files[f.name] = orig
        elif (
            f.name in vfiles
            and orig != vfiles[f.name]
            and dec[:4] == b"BNTX"
            and len(dec) >= 0x28
        ):
            # Guard against older Switch 1.5.0 layout __Combined.bntx (e.g. 919 textures)
            # downgrading newer 1.8.0/1.9.0 vanilla BNTX (927 textures, missing Portuguese/Thai/Zelda Notes
            # textures referenced by 1.9.0 .bflan animations -> null-pointer crash).
            try:
                v_bntx, _ = _unwrap_compression(vfiles[f.name])
            except Exception:
                v_bntx = b""
            if len(v_bntx) >= 0x28 and v_bntx[:4] == b"BNTX":
                mod_cnt = struct.unpack_from("<I", dec, 0x24)[0]
                van_cnt = struct.unpack_from("<I", v_bntx, 0x24)[0]
                if mod_cnt < van_cnt:
                    writer.files[f.name] = vfiles[f.name]
                    warnings.append(
                        f"Restored target vanilla BNTX {rel_path}/{f.name} "
                        f"(older mod had {mod_cnt} textures vs vanilla {van_cnt})"
                    )
                    changed = True
                else:
                    writer.files[f.name] = orig
            else:
                writer.files[f.name] = orig
        elif (
            f.name in vfiles
            and orig != vfiles[f.name]
            and (
                f.name.lower().endswith(".bnsh")
                or ("region" in Path(f.name).name.lower() and f.name.lower().endswith(".bflan"))
            )
        ):
            # Never let an older mod downgrade compiled Switch layout shaders (.bnsh) or
            # version-specific Region*Type.bflan animations against a newer target dump.
            writer.files[f.name] = vfiles[f.name]
            warnings.append(f"Restored target vanilla version-sensitive layout resource: {rel_path}/{f.name}")
            changed = True
        elif dec[:6] in {b"FLYT\xfe\xff", b"FLAN\xfe\xff"}:
            # Strip Wii U GamePad DRC-only layouts that do not exist on Switch
            if ("drc" in Path(f.name).name.lower() or b"Nt_GamePadIllust" in dec) and f.name not in vfiles:
                warnings.append(f"Removed Wii U-only GamePad layout: {rel_path}/{f.name}")
                changed = True
                continue
            converted_lyt = False
            if len(dec) >= 20:
                try:
                    conv_lyt = convert_layout_bytes(dec, dst_big_endian=False)
                    if is_layout_big_endian(conv_lyt) is False:
                        v_lyt = _unwrap_compression(vfiles[f.name])[0] if f.name in vfiles else None
                        conv_lyt, _ = repair_switch_bflyt_tev_modes(conv_lyt, v_lyt)
                        miss_p, miss_g = find_missing_vanilla_bflyt_symbols(conv_lyt, v_lyt)
                        if (miss_p or miss_g) and f.name in vfiles:
                            writer.files[f.name] = vfiles[f.name]
                            warnings.append(
                                f"Restored target vanilla BFLYT {rel_path}/{f.name} "
                                f"(older mod missing {len(miss_p)} pane(s), {len(miss_g)} group(s))"
                            )
                        else:
                            writer.files[f.name] = _wrap_compression(conv_lyt, comp)
                        converted_lyt = True
                        changed = True
                except Exception:
                    converted_lyt = False
            if not converted_lyt:
                if f.name in vfiles:
                    writer.files[f.name] = vfiles[f.name]
                    warnings.append(f"Replaced Big-Endian layout with Switch LE vanilla: {rel_path}/{f.name}")
                else:
                    warnings.append(f"Removed Wii U-only Big-Endian layout: {rel_path}/{f.name}")
                changed = True
        elif dec[:6] == b"FLYT\xff\xfe":
            v_lyt = None
            if f.name in vfiles:
                try:
                    v_lyt = _unwrap_compression(vfiles[f.name])[0]
                except Exception:
                    v_lyt = None
            miss_p, miss_g = find_missing_vanilla_bflyt_symbols(dec, v_lyt)
            if (miss_p or miss_g) and f.name in vfiles:
                writer.files[f.name] = vfiles[f.name]
                warnings.append(
                    f"Restored target vanilla BFLYT {rel_path}/{f.name} "
                    f"(older mod missing {len(miss_p)} pane(s), {len(miss_g)} group(s))"
                )
                changed = True
            else:
                repaired_lyt, tev_fixes = repair_switch_bflyt_tev_modes(dec, v_lyt)
                if tev_fixes > 0:
                    writer.files[f.name] = _wrap_compression(repaired_lyt, comp)
                    warnings.append(f"Repaired {tev_fixes} Switch BFLYT TevMode/flag(s): {rel_path}/{f.name}")
                    changed = True
                else:
                    writer.files[f.name] = orig
        elif is_eftb(dec):
            v_vfxb: bytes | None = None
            if f.name in vfiles:
                try:
                    v_unw, _ = _unwrap_compression(vfiles[f.name])
                    if is_vfxb(v_unw):
                        v_vfxb = v_unw
                except Exception:
                    v_vfxb = None
            converted_ptcl = False
            if v_vfxb is not None or donor_vfxb is not None:
                try:
                    conv_v = convert_eftb_to_vfxb(dec, vanilla_vfxb=v_vfxb, donor_vfxb=donor_vfxb)
                    writer.files[f.name] = _wrap_compression(conv_v, comp)
                    warnings.append(f"Converted Wii U EFTB -> Switch VFXB: {rel_path}/{f.name}")
                    converted_ptcl = True
                    changed = True
                except Exception:
                    converted_ptcl = False
            if not converted_ptcl:
                if f.name in vfiles:
                    writer.files[f.name] = vfiles[f.name]
                    warnings.append(f"Replaced Wii U EFTB effect binary with Switch vanilla: {rel_path}/{f.name}")
                else:
                    warnings.append(f"Removed unconverted Wii U EFTB effect binary: {rel_path}/{f.name}")
                changed = True
        elif _is_unconverted_wiiu_crash_binary(dec) is not None:
            reason = _is_unconverted_wiiu_crash_binary(dec)
            if f.name in vfiles:
                writer.files[f.name] = vfiles[f.name]
                warnings.append(f"Replaced {reason} with Switch vanilla: {rel_path}/{f.name}")
            else:
                warnings.append(f"Removed unconverted {reason}: {rel_path}/{f.name}")
            changed = True
        elif dec[:4] == b"SARC" and depth < 3:
            v_sub: bytes | None = None
            if f.name in vfiles:
                try:
                    v_sub, _ = _unwrap_compression(vfiles[f.name])
                except Exception:
                    v_sub = None
            # Restore missing Switch-only entries inside layout .sblarc archives too (e.g. Common.sblarc __ArchiveShader.bnsh & *NN_00.bflyt)
            sub_restore = restore_missing_vanilla and f.name.lower().endswith(".sblarc")
            new_sub, sub_changed = _sanitize_switch_sarc(
                dec,
                v_sub,
                warnings,
                f"{rel_path}/{f.name}",
                restore_missing_vanilla=sub_restore,
                mod_romfs_root=mod_romfs_root,
                donor_vfxb=donor_vfxb,
                depth=depth + 1,
            )
            if sub_changed:
                writer.files[f.name] = _wrap_compression(new_sub, comp)
                changed = True
            else:
                writer.files[f.name] = orig
        elif f.name.lower().endswith((".bas", ".sbas")) and dec[:4] == b"AAMP":
            v_bas = vfiles.get(f.name)
            fixed_bas, bas_changed, bas_msg = _repair_bas_bytes(orig, v_bas)
            if bas_changed:
                writer.files[f.name] = fixed_bas
                if bas_msg:
                    warnings.append(f"{bas_msg}: {rel_path}/{f.name}")
                changed = True
            else:
                writer.files[f.name] = orig
        elif f.name.endswith("Player_Link.bgparamlist") and dec[:4] == b"AAMP" and f.name in vfiles:
            # Strip unknown top-level AAMP lists absent from vanilla Player_Link.bgparamlist
            # (some Wii U/1.5.0 mods inject bogus list hashes that crash Switch 1.9.0 on boot).
            try:
                v_pl_dec, _ = _unwrap_compression(vfiles[f.name])
                v_pio = oead.aamp.ParameterIO.from_binary(v_pl_dec)
                m_pio = oead.aamp.ParameterIO.from_binary(dec)
                extra_lists = [k for k in list(m_pio.lists.keys()) if k not in v_pio.lists]
                if extra_lists:
                    for k in extra_lists:
                        del m_pio.lists[k]
                    writer.files[f.name] = _wrap_compression(bytes(m_pio.to_binary()), comp)
                    warnings.append(
                        f"Stripped {len(extra_lists)} unknown AAMP list(s) from {rel_path}/{f.name}"
                    )
                    changed = True
                else:
                    writer.files[f.name] = orig
            except Exception:
                writer.files[f.name] = orig
        else:
            writer.files[f.name] = orig

    # Normalize leading '/' when Switch vanilla SARC keys all require leading '/' (e.g. gamedata.ssarc & savedataformat.ssarc)
    if vfiles and writer.files and all(k.startswith("/") for k in vfiles):
        if any(not k.startswith("/") for k in writer.files):
            normalized: dict[str, bytes] = {}
            for k, v in writer.files.items():
                nk = k if k.startswith("/") else "/" + k
                normalized[nk] = bytes(v)
            writer.files.clear()
            for nk, v in normalized.items():
                writer.files[nk] = v
            warnings.append(f"Normalized leading '/' archive paths to match Switch vanilla: {rel_path}")
            changed = True

    if restore_missing_vanilla and vfiles:
        restored = 0
        for vname, vdata in vfiles.items():
            if vname in writer.files:
                continue
            # Prefer a loose converted mod file if the mod replaced that resource (e.g. Link.Tex.sbfres)
            loose_cand = mod_romfs_root / vname if mod_romfs_root is not None else None
            if loose_cand is not None and loose_cand.is_file():
                writer.files[vname] = loose_cand.read_bytes()
            else:
                writer.files[vname] = vdata
            restored += 1
            changed = True
        if restored:
            warnings.append(
                f"Restored {restored} Switch-required vanilla resource(s) missing from Wii U {rel_path}."
            )

    if not changed:
        return raw_sarc, False
    _, out_bytes = writer.write()
    return bytes(out_bytes), True


def _unwrap_compression(data: bytes) -> tuple[bytes, str | None]:
    if data.startswith(YAZ0_MAGIC):
        return bytes(oead.yaz0.decompress(data)), "yaz0"
    if data.startswith(ZSTD_MAGIC):
        dctx = zstandard.ZstdDecompressor()
        return dctx.decompress(data), "zstd"
    return data, None


def _wrap_compression(data: bytes, compression: str | None) -> bytes:
    if compression == "yaz0":
        return bytes(oead.yaz0.compress(data))
    if compression == "zstd":
        cctx = zstandard.ZstdCompressor()
        return cctx.compress(data)
    return data


def _convert_byml_bytes(
    raw: bytes,
    dst_big_endian: bool,
    base_raw: bytes | None = None,
    target_raw: bytes | None = None,
) -> tuple[bytes, bool, list[str]]:
    """Convert BYML endianness and optionally perform a type-preserving 3-way merge."""
    mod_doc = oead.byml.from_binary(raw)
    if base_raw and target_raw:
        base_doc = oead.byml.from_binary(base_raw)
        target_doc = oead.byml.from_binary(target_raw)
        merged_doc, conflicts = three_way_merge(base_doc, mod_doc, target_doc)
        return bytes(oead.byml.to_binary(merged_doc, big_endian=dst_big_endian)), True, conflicts

    return bytes(oead.byml.to_binary(mod_doc, big_endian=dst_big_endian)), False, []


def _convert_sarc_bytes(
    raw: bytes,
    dst_big_endian: bool,
    warnings: list[str],
    rel_path: str,
    base_raw: bytes | None = None,
    target_raw: bytes | None = None,
) -> tuple[bytes, int]:
    """Recursively convert SARC archive endianness and inner BYML/SARC entries (with 3-way BYML merge)."""
    archive = oead.Sarc(raw)
    base_map: dict[str, bytes] = {}
    target_map: dict[str, bytes] = {}
    if base_raw and target_raw:
        try:
            base_map = {f.name: bytes(f.data) for f in oead.Sarc(base_raw).get_files()}
            target_map = {f.name: bytes(f.data) for f in oead.Sarc(target_raw).get_files()}
        except Exception:
            base_map = {}
            target_map = {}

    dst_endian = oead.Endianness.Big if dst_big_endian else oead.Endianness.Little
    writer = oead.SarcWriter.from_sarc(archive)
    writer.set_endianness(dst_endian)
    writer.files.clear()
    merged_inner = 0

    for file_entry in archive.get_files():
        inner_name = file_entry.name
        inner_bytes = bytes(file_entry.data)
        inner_raw, inner_comp = _unwrap_compression(inner_bytes)

        if inner_raw[:2] in {b"BY", b"YB"}:
            b_inner = None
            t_inner = None
            if inner_name in base_map and inner_name in target_map:
                try:
                    b_inner, _ = _unwrap_compression(base_map[inner_name])
                    t_inner, _ = _unwrap_compression(target_map[inner_name])
                except Exception:
                    b_inner = None
                    t_inner = None
            converted_inner, did_3way, conflicts = _convert_byml_bytes(
                inner_raw, dst_big_endian, base_raw=b_inner, target_raw=t_inner
            )
            if did_3way:
                merged_inner += 1
            for c in conflicts:
                warnings.append(f"Merge conflict in {rel_path}/{inner_name}: {c}")
            writer.files[inner_name] = _wrap_compression(converted_inner, inner_comp)
        elif inner_raw[:4] == b"SARC":
            b_sub = None
            t_sub = None
            if inner_name in base_map and inner_name in target_map:
                try:
                    b_sub, _ = _unwrap_compression(base_map[inner_name])
                    t_sub, _ = _unwrap_compression(target_map[inner_name])
                except Exception:
                    b_sub = None
                    t_sub = None
            converted_inner, sub_merged = _convert_sarc_bytes(
                inner_raw,
                dst_big_endian,
                warnings,
                f"{rel_path}/{inner_name}",
                base_raw=b_sub,
                target_raw=t_sub,
            )
            merged_inner += sub_merged
            writer.files[inner_name] = _wrap_compression(converted_inner, inner_comp)
        elif inner_raw[:8] == MSBT_MAGIC:
            writer.files[inner_name] = _wrap_compression(
                convert_msbt_bytes(inner_raw, dst_big_endian), inner_comp
            )
        elif inner_raw[:4] in {BECO_MAGIC_BE, BECO_MAGIC_LE}:
            writer.files[inner_name] = _wrap_compression(
                convert_beco_bytes(inner_raw, dst_big_endian), inner_comp
            )
        elif inner_name.lower().endswith("animalunitspeed.bin") and detect_animal_unit_speed_be(inner_raw) is not None:
            writer.files[inner_name] = _wrap_compression(
                convert_animal_unit_speed_bytes(inner_raw, dst_big_endian), inner_comp
            )
        elif is_audio_cfg_big_endian(inner_raw) is not None and is_audio_cfg_big_endian(inner_raw) != dst_big_endian:
            try:
                writer.files[inner_name] = _wrap_compression(
                    convert_audio_cfg_bytes(inner_raw, dst_big_endian), inner_comp
                )
            except Exception:
                writer.files[inner_name] = inner_bytes
        elif is_xlnk_big_endian(inner_raw) is not None and is_xlnk_big_endian(inner_raw) != dst_big_endian:
            try:
                writer.files[inner_name] = _wrap_compression(
                    convert_xlnk_bytes(inner_raw, dst_big_endian), inner_comp
                )
            except Exception:
                writer.files[inner_name] = inner_bytes
        else:
            writer.files[inner_name] = inner_bytes

    _, out_bytes = writer.write()
    return bytes(out_bytes), merged_inner


def _detect_rstb_big_endian(raw: bytes, fallback_be: bool) -> bool:
    """Determine exact RSTB header endianness from byte length and counts."""
    if len(raw) >= 12 and raw[:4] == b"RSTB":
        le_crc, le_name = struct.unpack_from("<II", raw, 4)
        be_crc, be_name = struct.unpack_from(">II", raw, 4)
        le_match = (12 + 8 * le_crc + 132 * le_name) == len(raw)
        be_match = (12 + 8 * be_crc + 132 * be_name) == len(raw)
        if le_match and not be_match:
            return False
        if be_match and not le_match:
            return True
    return fallback_be


def _convert_rstb_bytes(raw: bytes, src_big_endian: bool, dst_big_endian: bool) -> bytes:
    """Convert RSTB table endianness cleanly using exact header endian detection."""
    actual_be = _detect_rstb_big_endian(raw, src_big_endian)
    table = rstb.ResourceSizeTable(raw, be=actual_be)
    out = io.BytesIO()
    table.write(out, be=dst_big_endian)
    return out.getvalue()


RSTB_EXCLUDED_PACKS = {"Pack/Bootup.pack", "Pack/Title.pack", "Pack/TitleBG.pack"}

# Tight empirically fitted Switch 64-bit RSTB memory envelopes (slope * uncompressed_size + intercept)
# across BotW 1.5.0 vanilla resources. Used for brand-new mod resources (not in vanilla RSTB) and
# incrementally on byte-growth deltas of modified vanilla resources, avoiding heap bloat on unchanged
# vanilla files.
SWITCH_RSTB_ENVELOPES: dict[str, tuple[float, int]] = {
    ".bphysics": (9.0, 1024),
    ".baiprog": (5.0, 1536),
    ".bas": (8.0, 2304),
    ".baslist": (6.0, 1280),
    ".baniminfo": (2.0, 48896),
    ".bassetting": (2.5, 96256),
    ".bdrop": (5.0, 1280),
    ".bgparamlist": (6.0, 1792),
    ".bphyssb": (5.0, 3328),
    ".hkcl": (2.0, 3328),
    ".hkrb": (1.05, 1024),
    ".hkrg": (1.05, 1024),
    ".hknm2": (1.05, 2048),
    ".hksc": (1.0, 29696),
    ".hktmrb": (1.0, 1792),
    ".bmodellist": (6.0, 512),
    ".bchemical": (9.0, 2048),
    ".batcl": (5.0, 1536),
    ".batcllist": (4.0, 1536),
    ".bbonectrl": (4.0, 2560),
    ".bcamanim": (1.0, 9728),
    ".bdmgparam": (1.05, 7168),
    ".blifecondition": (6.0, 1280),
    ".brecipe": (1.5, 1792),
    ".brgbw": (6.0, 1024),
    ".brgcon": (1.25, 6912),
    ".brgconfiglist": (2.5, 3840),
    ".bshop": (5.0, 1280),
    ".bxml": (1.25, 2560),
    ".bmscdef": (2.5, 20224),
    ".bars": (1.0, 1280),
    ".bactorpack": (1.0, 1024),
    ".beventpack": (1.0, 1024),
    ".bitemico": (1.05, 512),
    ".bmaptex": (1.0, 8704),
    ".esetlist": (1.0, 16896),
    ".genvb": (1.0, 1280),
    ".jpg": (1.0, 8704),
    ".mubin": (1.02, 2048),
    ".byml": (1.0, 1024),
    ".bfevfl": (1.0, 1024),
    ".sarc": (1.0, 1024),
    ".blarc": (1.0, 1024),
    ".baatarc": (1.0, 1024),
    ".beco": (1.0, 1024),
}

# Sub-archives whose own path IS a BotW RSTB entry (e.g. Message/Msg_USen.product.sarc,
# GameData/gamedata.sarc, Layout/Common.blarc, Sound/Attenuation/Attenuation.baatarc),
# but whose internal children (.msbt, .bgdata, .bflyt, .baroc) are NOT RSTB entries.
_RSTB_NO_RECURSE_SUFFIXES = (".sblarc", ".blarc", ".baatarc", ".sstera")
_RSTB_NO_RECURSE_PREFIXES = ("Message/", "GameData/", "Layout/", "Sound/Attenuation/", "Terrain/")

_RSTB_DLC_UNPREFIXED_ROOTS = (
    "Actor/",
    "Physics/",
    "Model/",
    "Sound/",
    "Effect/",
    "EventFlow/",
    "Camera/",
    "Demo/",
)


def _canonicalize_rstb_path(rel_path: str) -> str:
    suf = Path(rel_path).suffix
    if len(suf) > 2 and suf.startswith(".s") and suf.lower() != ".sarc":
        return rel_path[: -len(suf)] + "." + suf[2:]
    return rel_path


def _parse_switch_bfres_rstb_counts(dec_bytes: bytes) -> tuple[int, int, int, int] | None:
    """Return ``(models, shapes, materials, anims)`` for a Switch FRES v0.5.0.3 buffer, or ``None``."""
    if len(dec_bytes) < 0xD0 or dec_bytes[:8] != b"FRES    ":
        return None
    m_arr = struct.unpack_from("<Q", dec_bytes, 0x28)[0]
    m_cnt = struct.unpack_from("<H", dec_bytes, 0xBC)[0]
    skla, mata, bona, shpa, scna = struct.unpack_from("<HHHHH", dec_bytes, 0xBE)
    anims = skla + mata + bona + shpa + scna
    shps = 0
    mats = 0
    for mi in range(m_cnt):
        mo = m_arr + mi * 0x78
        if mo + 0x78 > len(dec_bytes):
            break
        _, s, m = struct.unpack_from("<HHH", dec_bytes, mo + 0x68)
        shps += s
        mats += m
    return m_cnt, shps, mats, anims


def _switch_rstb_slope(canon_rstb: str, dec_bytes: bytes) -> float:
    low = canon_rstb.lower()
    ext = Path(low).suffix
    if ext == ".bfres":
        if ".tex." in low or ".tex1." in low or ".tex2." in low or "_animation." in low:
            return 1.0
        if dec_bytes[:8] == b"FRES    " and len(dec_bytes) >= 0xBE:
            if struct.unpack_from("<H", dec_bytes, 0xBC)[0] == 0:
                return 1.0
        return 1.65
    env = SWITCH_RSTB_ENVELOPES.get(ext)
    return env[0] if env is not None else 1.0


def _estimate_switch_rstb_size(canon_rstb: str, dec_len: int, dec_bytes: bytes = b"") -> int:
    """Return a Switch 64-bit safe RSTB size floor for a modified or brand-new resource."""
    if dec_len <= 0:
        return 0
    low = canon_rstb.lower()
    ext = Path(low).suffix
    if ext == ".bfres":
        if ".tex." in low or ".tex1." in low or ".tex2." in low:
            sz = dec_len + 0x10000
            return ((sz + 31) // 32) * 32
        counts = _parse_switch_bfres_rstb_counts(dec_bytes)
        if counts is not None:
            m_cnt, shps, mats, anims = counts
            if m_cnt == 0:
                # Animation / shader / scene-only Switch BFRES (verified 0/61 misses vs vanilla)
                sz = dec_len + max(0x10000, 0x4000 + 1024 * anims)
            else:
                # Structural Switch gsys::ModelResource parse-heap envelope
                # (verified 0/5,876 misses across all vanilla Switch Base+DLC .sbfres files)
                overhead = (
                    57344
                    + 2000 * m_cnt
                    + 5200 * mats
                    + 21000 * shps
                    + 1000 * anims
                    + int(dec_len * 0.005)
                )
                sz = dec_len + overhead
            return ((sz + 31) // 32) * 32
        slope = _switch_rstb_slope(canon_rstb, dec_bytes)
        if slope <= 1.0:
            sz = dec_len + 0x10000
        else:
            sz = int(dec_len * slope) + 0x18000
        return ((sz + 31) // 32) * 32
    env = SWITCH_RSTB_ENVELOPES.get(ext)
    if env is None:
        return 0
    slope, intercept = env
    sz = int(dec_len * slope) + intercept
    return ((sz + 31) // 32) * 32


def _is_same_botw_content(dec_bytes: bytes, van_dec: bytes | None) -> bool:
    """Return True if a converted Switch file has identical content to vanilla Switch."""
    if van_dec is None:
        return False
    if dec_bytes == van_dec:
        return True
    # Re-serialized Wii U -> Switch BYML with identical parsed tree (e.g. GameROMPlayer.baniminfo
    # or unmodified Map *_Static.smubin) has identical Switch runtime memory needs to vanilla.
    if dec_bytes[:2] == b"YB" and van_dec[:2] == b"YB" and abs(len(dec_bytes) - len(van_dec)) <= 64:
        try:
            return oead.byml.from_binary(dec_bytes) == oead.byml.from_binary(van_dec)
        except Exception:
            return False
    return False


def _rebuild_botw_rstb(
    mod_root_dir: Path,
    base_rstb_path: Path,
    out_rstb_path: Path,
    big_endian: bool,
    dlc_romfs_dir: Path | None = None,
    vanilla_romfs_dir: Path | None = None,
    vanilla_dlc_romfs_dir: Path | None = None,
    merge_existing_rstb: bool = True,
) -> int:
    """Merge target-platform mod RSTB (if any) + computed file sizes onto the vanilla RSTB floor.

    Never drops a vanilla entry and never shrinks any entry below its vanilla size.
    Recursively scans nested SARCs (Pack/*.pack, Actor/Pack/*.sbactorpack, Event/*.sbeventpack,
    etc.) up to depth 3. Preserves exact vanilla sizes for unchanged vanilla resources (0 B bloat),
    applies Switch 64-bit envelopes + proportional growth to modified/new resources (including
    modified files that shrank on disk), skips foreign-platform Wii U RSTB tables when building a
    Switch RSTB, and aligns all grown/added/merged Switch entries to 32-byte boundaries.
    """
    base_raw, _ = _unwrap_compression(base_rstb_path.read_bytes())
    vanilla_table = rstb.ResourceSizeTable(base_raw, be=big_endian)
    table = rstb.ResourceSizeTable(base_raw, be=big_endian)

    # Merge any existing same-platform mod RSTB (e.g. from Switch BCML/UKMM) taking max(vanilla, mod),
    # ignoring foreign-endian (Wii U -> Switch) tables and corrupted >256 MB tables.
    max_sane_size = 256 * 1024 * 1024
    if merge_existing_rstb and out_rstb_path.exists():
        try:
            mod_raw, _ = _unwrap_compression(out_rstb_path.read_bytes())
            mod_be = _detect_rstb_big_endian(mod_raw, big_endian)
            if mod_be == big_endian:
                mod_table = rstb.ResourceSizeTable(mod_raw, be=mod_be)
                has_corrupt = any(sz > max_sane_size for sz in mod_table.crc32_map.values()) or any(
                    sz > max_sane_size for sz in mod_table.name_map.values()
                )
                if not has_corrupt:
                    for crc, sz in mod_table.crc32_map.items():
                        eff_sz = ((sz + 31) // 32) * 32 if (not big_endian and sz > 0) else sz
                        if eff_sz > table.crc32_map.get(crc, 0):
                            table.crc32_map[crc] = eff_sz
                    for name, sz in mod_table.name_map.items():
                        if not big_endian and name.lower().endswith((".tex1.bfres", ".tex2.bfres")):
                            continue
                        if not big_endian and name.lower().endswith(".pack") and not vanilla_table.is_in_table(name):
                            continue
                        eff_sz = ((sz + 31) // 32) * 32 if (not big_endian and sz > 0) else sz
                        if eff_sz > table.name_map.get(name, 0):
                            table.name_map[name] = eff_sz
        except Exception:
            pass

    calc = rstb.SizeCalculator()
    updated_entries = 0

    def _grow_entry(canon_key: str, dec_bytes: bytes, van_dec: bytes | None = None) -> None:
        nonlocal updated_entries
        ext = Path(canon_key).suffix
        is_exact_switch_bfres = (
            not big_endian
            and ext.lower() == ".bfres"
            and _parse_switch_bfres_rstb_counts(dec_bytes) is not None
        )
        if not big_endian:
            v_size = vanilla_table.get_size(canon_key)
            if v_size > 0 and _is_same_botw_content(dec_bytes, van_dec):
                # Unchanged vanilla resource: v_size is already exact; never bloat or keep stale bloat
                if is_exact_switch_bfres and table.get_size(canon_key) != v_size:
                    table.set_size(canon_key, v_size)
                return
            size = calc.calculate_file_size_with_ext(dec_bytes, big_endian, ext, True)
            size = max(size, _estimate_switch_rstb_size(canon_key, len(dec_bytes), dec_bytes))
            if not is_exact_switch_bfres and v_size > 0 and van_dec is not None and len(dec_bytes) > len(van_dec):
                # Preserve vanilla's own Switch memory ratio when it exceeds the generic slope
                # for non-BFRES resources (Switch BFRES uses exact structural counts above so
                # high-poly meshes don't inherit bogus linear 2x bloat).
                delta = len(dec_bytes) - len(van_dec)
                eff_slope = max(_switch_rstb_slope(canon_key, dec_bytes), v_size / max(1, len(van_dec)))
                inc_sz = v_size + int(delta * eff_slope) + 1024
                size = max(size, inc_sz)
            if size > 0:
                size = ((size + 31) // 32) * 32
        else:
            size = calc.calculate_file_size_with_ext(dec_bytes, big_endian, ext, True)
            if size <= 0 and canon_key.lower().endswith(".bfres"):
                size = ((len(dec_bytes) + 0x10000 + 31) // 32) * 32
        if is_exact_switch_bfres:
            # For on-disk Switch FRES v0.5.0.3 binaries, the structural formula has 0/5,876 misses
            # vs vanilla; authoritatively set max(vanilla, structural) to grow undersized high-shape
            # models AND reclaim hundreds of MB of stale UKMM/1.65x bloat from pre-merged RSTBs.
            target_sz = max(v_size, size)
            if target_sz > 0 and table.get_size(canon_key) != target_sz:
                table.set_size(canon_key, target_sz)
                updated_entries += 1
        elif size > 0 and size > table.get_size(canon_key):
            table.set_size(canon_key, size)
            updated_entries += 1

    def _scan_sarc_for_rstb(
        sarc_bytes: bytes,
        prefix: str,
        van_sarc_bytes: bytes | None = None,
        depth: int = 0,
    ) -> None:
        if depth >= 3:
            return
        try:
            sarc = oead.Sarc(sarc_bytes)
        except Exception:
            return
        van_map: dict[str, bytes] = {}
        if van_sarc_bytes is not None and van_sarc_bytes[:4] == b"SARC":
            try:
                van_map = {vf.name.lstrip("/"): bytes(vf.data) for vf in oead.Sarc(van_sarc_bytes).get_files()}
            except Exception:
                van_map = {}

        for pf in sarc.get_files():
            pname = pf.name.lstrip("/")
            if not pname or "/" not in pname:
                continue
            try:
                pdec, _ = _unwrap_compression(bytes(pf.data))
            except Exception:
                continue
            vdec: bytes | None = None
            vraw = van_map.get(pname)
            if vraw is not None:
                try:
                    vdec, _ = _unwrap_compression(vraw)
                except Exception:
                    vdec = None
            inner_canon = _canonicalize_rstb_path(pname)
            if prefix:
                _grow_entry(f"{prefix}{inner_canon}", pdec, van_dec=vdec)
                if inner_canon.startswith(_RSTB_DLC_UNPREFIXED_ROOTS):
                    _grow_entry(inner_canon, pdec, van_dec=vdec)
            else:
                _grow_entry(inner_canon, pdec, van_dec=vdec)
            # Recurse into nested actor/event/terrain SARCs, but not leaf archives
            # (Common.sblarc, Msg_*.ssarc, gamedata.ssarc, Attenuation.baatarc) whose
            # internal entries are never registered in RSTB.
            if (
                pdec[:4] == b"SARC"
                and not pname.lower().endswith(_RSTB_NO_RECURSE_SUFFIXES)
                and not pname.startswith(_RSTB_NO_RECURSE_PREFIXES)
            ):
                _scan_sarc_for_rstb(pdec, prefix, van_sarc_bytes=vdec, depth=depth + 1)

    roots: list[tuple[Path, str, Path | None]] = [(mod_root_dir, "", vanilla_romfs_dir)]
    if dlc_romfs_dir is not None and dlc_romfs_dir.is_dir():
        roots.append((dlc_romfs_dir, "Aoc/0010/", vanilla_dlc_romfs_dir))

    for scan_root, prefix, van_root in roots:
        for out_file in scan_root.rglob("*"):
            if not out_file.is_file():
                continue
            rel = out_file.relative_to(scan_root).as_posix()
            canon = f"{prefix}{rel}"
            if canon == "System/Resource/ResourceSizeTable.product.srsizetable":
                continue

            try:
                raw_bytes = out_file.read_bytes()
                dec_bytes, _ = _unwrap_compression(raw_bytes)
            except Exception:
                continue

            van_dec: bytes | None = None
            if van_root is not None:
                for base_v in ((van_root, van_root / "0010") if prefix else (van_root,)):
                    cand = base_v / rel
                    if cand.is_file():
                        try:
                            van_dec, _ = _unwrap_compression(cand.read_bytes())
                        except Exception:
                            van_dec = None
                        break

            # Pack/*.pack archives, Terrain .sstera, and .log/.txt are never top-level RSTB entries on Switch
            # (Actor/ActorInfo.product.byml IS a top-level RSTB entry and MUST grow when mods add custom actors!)
            is_excluded_pack = (
                rel in RSTB_EXCLUDED_PACKS
                or (rel.startswith("Pack/") and rel.endswith(".pack"))
                or rel.lower().endswith(".sstera")
                or rel.lower().endswith((".log", ".txt"))
            )
            if not is_excluded_pack:
                canon_rstb = _canonicalize_rstb_path(canon)
                _grow_entry(canon_rstb, dec_bytes, van_dec=van_dec)
            elif not big_endian:
                # Strip stale/leaked Pack/*.pack & Aoc/0010/Pack/*.pack entries imported from mod RSTBs
                # (vanilla Switch RSTB never registers .pack archives; a stale undersized entry such as
                # Aoc/0010/Pack/AocMainField.pack or Pack/Dungeon030.pack crashes ResourceMgr on load).
                for stale_k in {canon, _canonicalize_rstb_path(canon), rel, _canonicalize_rstb_path(rel)}:
                    if not vanilla_table.is_in_table(stale_k) and table.is_in_table(stale_k):
                        table.delete_entry(stale_k)

            # Recursively grow RSTB entries for inner resources inside ANY SARC
            # (Pack/*.pack, Actor/Pack/*.sbactorpack, Event/*.sbeventpack, nested packs)
            if dec_bytes[:4] == b"SARC" and not rel.lower().endswith(_RSTB_NO_RECURSE_SUFFIXES):
                _scan_sarc_for_rstb(dec_bytes, prefix, van_sarc_bytes=van_dec, depth=0)

    buf = io.BytesIO()
    table.write(buf, be=big_endian)
    out_rstb_path.parent.mkdir(parents=True, exist_ok=True)
    out_rstb_path.write_bytes(bytes(oead.yaz0.compress(buf.getvalue())))
    return updated_entries


def _bfres_shape_mat_counts(raw: bytes) -> tuple[int, int]:
    """Return (total_shapes, total_materials) across all FMDLs in an uncompressed Switch FRES."""
    if len(raw) < 0xC0 or raw[:4] != b"FRES":
        return 0, 0
    fmdl_off = struct.unpack_from("<Q", raw, 0x28)[0]
    fmdl_cnt = struct.unpack_from("<H", raw, 0xB8)[0]
    if fmdl_cnt == 0 or fmdl_cnt > 64:
        fmdl_cnt = 1
    shapes = 0
    mats = 0
    for i in range(fmdl_cnt):
        mo = fmdl_off + i * 0x78
        if mo + 0x78 <= len(raw) and raw[mo : mo + 4] == b"FMDL":
            shapes += struct.unpack_from("<H", raw, mo + 0x6A)[0]
            mats += struct.unpack_from("<H", raw, mo + 0x6C)[0]
    return shapes, mats


def _scan_switch_bfres_complexity(romfs_dir: Path | None) -> dict[str, tuple[int, int]]:
    """Map BFRES stem -> (shapes, materials) for Model/*.sbfres and Pack/Dungeon*.pack DgnMrgPrt models."""
    out: dict[str, tuple[int, int]] = {}
    if romfs_dir is None or not romfs_dir.is_dir():
        return out
    model_dir = romfs_dir / "Model"
    if model_dir.is_dir():
        for p in model_dir.glob("*.sbfres"):
            if ".Tex" in p.name:
                continue
            try:
                dec, _ = _unwrap_compression(p.read_bytes())
                sm = _bfres_shape_mat_counts(dec)
                if sm[0] or sm[1]:
                    out[p.stem] = sm
            except Exception:
                continue
    pack_dir = romfs_dir / "Pack"
    if pack_dir.is_dir():
        for dp in pack_dir.glob("Dungeon*.pack"):
            try:
                dec_p, _ = _unwrap_compression(dp.read_bytes())
                if dec_p[:4] != b"SARC":
                    continue
                for f in oead.Sarc(dec_p).get_files():
                    if f.name.startswith("Model/DgnMrgPrt_") and f.name.endswith(".sbfres") and ".Tex" not in f.name:
                        dec_m, _ = _unwrap_compression(bytes(f.data))
                        sm = _bfres_shape_mat_counts(dec_m)
                        if sm[0] or sm[1]:
                            out[Path(f.name).stem] = sm
            except Exception:
                continue
    return out


def _upgrade_switch_actor_info(
    actor_info_path: Path,
    vanilla_actor_info_path: Path | None,
    *,
    from_wiiu: bool,
    warnings: list[str],
    romfs_dir: Path | None = None,
    vanilla_romfs_dir: Path | None = None,
) -> tuple[int, int]:
    """Upgrade Wii U 32-bit ActorInfo.product.sbyml instSize values to Switch 64-bit sizes,
    and ensure modded high-shape/high-material BFRES actors (e.g. Better Shrines DgnMrgPrt_Dungeon059
    with 133 shapes / 11 mats or DgnMrgPrt_Dungeon030 with 196 shapes / 126 mats) have enough
    per-actor sead::ExpHeap instSize so gsys::Model material allocation never OOMs.
    """
    if not actor_info_path.is_file():
        return 0, 0
    raw = actor_info_path.read_bytes()
    dec, comp = _unwrap_compression(raw)
    if dec[:2] not in {b"YB", b"BY"}:
        return 0, 0
    ver = struct.unpack_from(">H" if dec[:2] == b"BY" else "<H", dec, 2)[0]
    doc = oead.byml.from_binary(dec)
    if not isinstance(doc, (dict, oead.byml.Hash)) or "Actors" not in doc:
        return 0, 0

    sw_van_inst: dict[str, int] = {}
    sw_van_prof_max: dict[str, int] = {}
    sw_van_by_bfres_model: dict[tuple[str, str], int] = {}
    sw_van_by_bfres_prof: dict[tuple[str, str], int] = {}
    if vanilla_actor_info_path is not None and vanilla_actor_info_path.is_file():
        try:
            v_dec, _ = _unwrap_compression(vanilla_actor_info_path.read_bytes())
            v_doc = oead.byml.from_binary(v_dec)
            for va in v_doc.get("Actors", []):
                vname = str(va.get("name", ""))
                vinst = int(va.get("instSize", 0))
                vprof = str(va.get("profile", ""))
                vbfres = str(va.get("bfres", ""))
                vmodel = str(va.get("mainModel", ""))
                if vname and vinst > 0:
                    sw_van_inst[vname] = vinst
                    if vprof and vinst > sw_van_prof_max.get(vprof, 0):
                        sw_van_prof_max[vprof] = vinst
                    if vbfres:
                        if vmodel and vinst > sw_van_by_bfres_model.get((vbfres, vmodel), 0):
                            sw_van_by_bfres_model[(vbfres, vmodel)] = vinst
                        if vprof and vinst > sw_van_by_bfres_prof.get((vbfres, vprof), 0):
                            sw_van_by_bfres_prof[(vbfres, vprof)] = vinst
        except Exception:
            sw_van_inst = {}

    actors = doc["Actors"]
    # Collect empirical (wiiu_inst, switch_inst) pairs per profile from shared undersized vanilla actors
    prof_pairs: dict[str, list[tuple[int, int]]] = {}
    for a in actors:
        name = str(a.get("name", ""))
        sw_v = sw_van_inst.get(name, 0)
        m_v = int(a.get("instSize", 0))
        if sw_v > 0 and 0 < m_v < sw_v:
            prof = str(a.get("profile", ""))
            prof_pairs.setdefault(prof, []).append((m_v, sw_v))

    mod_bfres_sm = _scan_switch_bfres_complexity(romfs_dir)
    van_bfres_sm = _scan_switch_bfres_complexity(vanilla_romfs_dir) if mod_bfres_sm else {}

    is_wiiu_table = from_wiiu or bool(prof_pairs)
    if not is_wiiu_table and not mod_bfres_sm and not sw_van_by_bfres_model and not sw_van_by_bfres_prof:
        return 0, 0

    def _align(val: int, boundary: int) -> int:
        return ((val + boundary - 1) // boundary) * boundary

    upgraded_van = 0
    upgraded_new = 0
    upgraded_bfres = 0
    upgraded_clone = 0
    changed = False

    for a in actors:
        name = str(a.get("name", ""))
        if "instSize" not in a:
            continue
        m_v = int(a["instSize"])
        if m_v <= 0:
            continue
        sw_v = sw_van_inst.get(name, 0)
        cur_v = m_v
        if is_wiiu_table:
            if sw_v > 0:
                new_v = max(cur_v, sw_v)
                if new_v % 8 != 0:
                    new_v = _align(new_v, 8)
                if new_v != cur_v:
                    cur_v = new_v
                    upgraded_van += 1
                    changed = True
            elif from_wiiu or prof_pairs:
                # Brand-new mod actor authored on Wii U: scale 32-bit instSize to 64-bit Switch heap
                prof = str(a.get("profile", ""))
                pts = prof_pairs.get(prof, [])
                if pts:
                    near = [s / w for w, s in pts if 0.5 * cur_v <= w <= 2.0 * cur_v]
                    ratio = max(near) if near else max(s / w for w, s in pts)
                    est = _align(int(cur_v * ratio * 1.10), 64)
                else:
                    if cur_v < 10_000:
                        est = _align(int(cur_v * 4.2), 64)
                    else:
                        est = _align(max(int(cur_v * 1.9) + 70_000, int(cur_v * 2.75)), 64)
                    # Guard against double-scaling an already Switch-sized custom actor when no
                    # shared Wii U vanilla entries were present (e.g. pre-scaled BCML/UKMM entry).
                    pmax = sw_van_prof_max.get(prof, 0)
                    if not prof_pairs and pmax > 0 and cur_v >= pmax:
                        est = _align(cur_v, 8)
                if est > cur_v:
                    cur_v = est
                    upgraded_new += 1
                    changed = True

        # Custom clone actors reusing a vanilla Switch (bfres, mainModel) or (bfres, profile)
        # must have at least the vanilla Switch 64-bit instSize (many Wii U/UKMM mods ship
        # custom *C clone actors with 32-bit Wii U instSize that OOM inside shrines).
        if sw_v == 0:
            abfres = str(a.get("bfres", ""))
            amodel = str(a.get("mainModel", ""))
            aprof = str(a.get("profile", ""))
            if abfres:
                clone_floor = (
                    sw_van_by_bfres_model.get((abfres, amodel), 0)
                    or sw_van_by_bfres_prof.get((abfres, aprof), 0)
                )
                if clone_floor > cur_v:
                    cur_v = _align(clone_floor, 64)
                    upgraded_clone += 1
                    changed = True

        # BFRES shape/material-complexity floor for custom actors and grown vanilla models
        bfres_key = str(a.get("bfres") or name)
        ms_mm = mod_bfres_sm.get(bfres_key) or mod_bfres_sm.get(name)
        if ms_mm is not None:
            m_sh, m_ma = ms_mm
            vs_vm = van_bfres_sm.get(bfres_key) or van_bfres_sm.get(name)
            grew_over_van = vs_vm is None or m_sh > vs_vm[0] or m_ma > vs_vm[1]
            if (sw_v == 0) or grew_over_van:
                min_bfres = _align(m_sh * 28_672 + m_ma * 8_192 + 131_072, 64)
                if cur_v < min_bfres:
                    cur_v = min_bfres
                    upgraded_bfres += 1
                    changed = True

        if cur_v != m_v:
            a["instSize"] = oead.S32(cur_v)

    if changed:
        out_byml = bytes(oead.byml.to_binary(doc, big_endian=False, version=ver))
        actor_info_path.write_bytes(_wrap_compression(out_byml, comp))
        extras = []
        if upgraded_clone:
            extras.append(f"{upgraded_clone} vanilla-model clone")
        if upgraded_bfres:
            extras.append(f"{upgraded_bfres} BFRES-grown")
        extra_note = f", {', '.join(extras)}" if extras else ""
        warnings.append(
            f"Upgraded ActorInfo.product.sbyml instSize for Switch 64-bit "
            f"({upgraded_van} vanilla + {upgraded_new} new actor(s){extra_note})."
        )
    return upgraded_van, upgraded_new + upgraded_clone + upgraded_bfres


def _pack_loose_mainfield_statics(
    romfs_dir: Path,
    pack_rel: str,
    vanilla_pack_path: Path | None,
    warnings: list[str],
    label: str,
) -> int:
    """Pack loose Map/MainField/*/*_Static.smubin & *_TeraTree.sblwp into TitleBG.pack / AocMainField.pack.

    On Wii U Cemu, mods often ship loose `Map/MainField/*/*_Static.smubin` alongside a 0-byte
    `AocMainField.pack` placeholder. On Switch, BotW reads MainField Static maps from the pack
    archive first, so loose Static files are ignored unless packed on top of the Switch vanilla pack.
    """
    mf_dir = romfs_dir / "Map" / "MainField"
    if not mf_dir.is_dir():
        return 0
    loose = sorted(
        p for p in mf_dir.rglob("*")
        if p.is_file() and (p.name.endswith("_Static.smubin") or p.name.endswith("_TeraTree.sblwp"))
    )
    if not loose:
        return 0
    pack_path = romfs_dir / pack_rel
    base_path = pack_path if (pack_path.is_file() and pack_path.stat().st_size > 0) else vanilla_pack_path
    if base_path is None or not base_path.is_file():
        return 0
    try:
        raw_pack, comp = _unwrap_compression(base_path.read_bytes())
        if raw_pack[:4] != b"SARC":
            return 0
        sarc = oead.Sarc(raw_pack)
        existing = {f.name: bytes(f.data) for f in sarc.get_files()}
        writer = oead.SarcWriter.from_sarc(sarc)
        writer.set_endianness(oead.Endianness.Little)
        packed = 0
        for p in loose:
            rel_key = p.relative_to(romfs_dir).as_posix()
            data = p.read_bytes()
            if existing.get(rel_key) != data:
                writer.files[rel_key] = data
                packed += 1
        if packed > 0:
            pack_path.parent.mkdir(parents=True, exist_ok=True)
            _, out_sarc = writer.write()
            pack_path.write_bytes(_wrap_compression(bytes(out_sarc), comp))
            warnings.append(f"Packed {packed} loose {label} Static/TeraTree map file(s) into {pack_rel} for Switch.")
        return packed
    except Exception as exc:
        warnings.append(f"Warning: could not pack loose {label} Static maps into {pack_rel}: {exc}")
        return 0


def _mirror_botw_language_packs(pack_dir: Path, warnings: list[str]) -> int:
    """Mirror Bootup_EUen.pack <-> Bootup_USen.pack (and EUfr/USfr, EUes/USes) when only one region exists."""
    if not pack_dir.is_dir():
        return 0
    mirrored = 0
    for a, b in LANG_MIRROR_PAIRS:
        for src_lang, dst_lang in ((a, b), (b, a)):
            src_p = pack_dir / f"Bootup_{src_lang}.pack"
            dst_p = pack_dir / f"Bootup_{dst_lang}.pack"
            if src_p.is_file() and not dst_p.is_file():
                try:
                    raw = src_p.read_bytes()
                    sarc = oead.Sarc(raw)
                    writer = oead.SarcWriter.from_sarc(sarc)
                    writer.files.clear()
                    for f in sarc.get_files():
                        new_name = f.name.replace(f"Msg_{src_lang}", f"Msg_{dst_lang}")
                        writer.files[new_name] = bytes(f.data)
                    _, out_bytes = writer.write()
                    dst_p.write_bytes(bytes(out_bytes))
                    warnings.append(
                        f"Mirrored language pack Bootup_{src_lang}.pack -> Bootup_{dst_lang}.pack for cross-region text."
                    )
                    mirrored += 1
                except Exception:
                    pass
    return mirrored


def _resolve_vanilla_match(
    dump_root: Path | None, rel_path: str, dlc_dump_root: Path | None = None
) -> Path | None:
    parts = Path(rel_path).parts
    if parts and parts[0].lower() == "dlc":
        if dlc_dump_root is None:
            return None
        # dlc/01007EF00011F001/romfs/<sub...>
        sub = Path(*parts[3:]) if len(parts) >= 3 and parts[2].lower() == "romfs" else Path(*parts[1:])
        for base in (dlc_dump_root, dlc_dump_root / "0010"):
            candidate = base / sub
            if candidate.exists() and candidate.is_file():
                return candidate
        return None
    if not dump_root:
        return None
    sub = Path(*parts[1:]) if parts and parts[0].lower() in {"romfs", "content"} else Path(rel_path)
    candidate = dump_root / sub
    return candidate if candidate.exists() and candidate.is_file() else None


def convert_mod(
    source_path: Path,
    target: ConversionTarget,
    output_dir: Path,
    source_override: ConversionTarget | None = None,
    dumps_config_path: Path | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
    output_name: str | None = None,
) -> ConversionResult:
    """Convert a mod archive or directory into a target-formatted .zip package."""
    def _report(pct: int, msg: str) -> None:
        if progress_cb is not None:
            progress_cb(pct, msg)

    _report(3, f"Staging {source_path.name}…")
    dumps_cfg: dict[str, Any] = {}
    if dumps_config_path and dumps_config_path.exists():
        dumps_cfg = load_dumps_config(dumps_config_path)

    output_dir.mkdir(parents=True, exist_ok=True)
    out_name = output_name or f"{source_path.stem}_{target.game.value}_{target.platform.value}_{target.version}.zip"
    out_zip = output_dir / out_name

    with tempfile.TemporaryDirectory(prefix="zmc_conv_") as tmp_root:
        tmp_path = Path(tmp_root)
        active_source = source_path
        staged = stage_mod(active_source, tmp_path / "stage")
        # Unwrap GameBanana-style wrapper zips containing a single .bnp / UKMM .zip inside
        nested = unwrap_nested_archive(staged)
        if nested is not None:
            active_source = nested
            staged = stage_mod(active_source, tmp_path / "stage_inner")
        out_stage = tmp_path / "out"
        out_stage.mkdir(parents=True, exist_ok=True)

        try:
            all_files = [p for p in sorted(staged.root.rglob("*")) if p.is_file()]
            entries = [
                classify_file(p, p.relative_to(staged.root).as_posix())
                for p in all_files
            ]
            det_game, det_plat = detect_game_and_platform(entries, staged_root=staged.root)

            src_game = source_override.game if source_override else (det_game if det_game != Game.UNKNOWN else target.game)
            src_plat = source_override.platform if source_override else (det_plat if det_plat != Platform.UNKNOWN else target.platform)
            src_ver = source_override.version if source_override else "auto"

            if src_game != target.game:
                raise ValueError(
                    f"Cross-game conversion ({src_game.value} -> {target.game.value}) is not supported."
                )

            src_dump = _find_dump_root(dumps_cfg, src_game, src_plat, src_ver) if src_ver != "auto" else None
            dst_dump = _find_dump_root(dumps_cfg, target.game, target.platform, target.version)
            dst_dlc_dump = _find_dlc_dump_root(dumps_cfg, target.game, target.platform, target.version, dst_dump)
            # Never run a 3-way merge when source and target resolve to the exact same dump
            can_3way = (
                src_dump is not None
                and dst_dump is not None
                and src_dump.resolve() != dst_dump.resolve()
            )
            any_totk_dump = (
                dst_dump or src_dump or _find_any_dump_root(dumps_cfg, Game.TOTK, Platform.SWITCH)
                if target.game == Game.TOTK
                else None
            )

            src_zctx = TotkZstdContext(src_dump or any_totk_dump) if target.game == Game.TOTK else None
            dst_zctx = TotkZstdContext(dst_dump or any_totk_dump) if target.game == Game.TOTK else None

            bridged = False
            bcml_merged = False
            bcml2_native = False
            bnp_opt_names: list[str] = []
            ukmm_summary = ""
            orig_src_plat = src_plat
            if (
                src_game == Game.BOTW
                and target.platform == Platform.SWITCH
                and is_bcml2_bnp(staged.root)
            ):
                # Legacy BCML 2.x .bnp: handle natively without UBOTW-Converter/BCML 3.x
                bcml2_native = True
            elif (
                src_game == Game.BOTW
                and target.platform == Platform.SWITCH
                and is_ukmm_mod(staged.root)
                and ukmm_available()
            ):
                ukmm_input = (
                    active_source
                    if active_source.is_file() and zipfile.is_zipfile(active_source)
                    else staged.root
                )
                deployed_dir, ukmm_summary = deploy_ukmm_mod_to_switch(
                    ukmm_input,
                    tmp_path / "ukmm_deploy",
                    convert_wiiu_assets=(src_plat == Platform.WIIU),
                    dump_root=dst_dump,
                    progress_cb=_report,
                )
                staged.cleanup()
                staged = stage_mod(deployed_dir, tmp_path / "stage_ukmm")
                all_files = [p for p in sorted(staged.root.rglob("*")) if p.is_file()]
                entries = [
                    classify_file(p, p.relative_to(staged.root).as_posix())
                    for p in all_files
                ]
                src_plat = Platform.SWITCH
                bridged = True
            elif (
                src_game == Game.BOTW
                and target.platform == Platform.SWITCH
                and active_source.suffix.lower() == ".bnp"
            ):
                switch_bnps: list[Path] = []
                bnp_opt_names: list[str] = []
                if src_plat == Platform.WIIU and ubotw_available():
                    switch_bnps, bnp_opt_names = convert_wiiu_bnp_layers(
                        active_source, tmp_path / "ubotw", progress_cb=_report
                    )
                    src_plat = Platform.SWITCH
                    bridged = True
                elif src_plat == Platform.SWITCH:
                    switch_bnps = [active_source]

                if switch_bnps and bcml_available():
                    opt_msg = f" + {len(bnp_opt_names)} modular option(s)" if bnp_opt_names else ""
                    _report(-1, f"Merging ActorInfo, Bootup.pack & Map Static{opt_msg} (BCML)…")
                    merged_archive = merge_switch_bnps(switch_bnps, tmp_path / "bcml_merge")
                    staged.cleanup()
                    staged = stage_mod(merged_archive, tmp_path / "stage_merged")
                    all_files = [p for p in sorted(staged.root.rglob("*")) if p.is_file()]
                    entries = [
                        classify_file(p, p.relative_to(staged.root).as_posix())
                        for p in all_files
                    ]
                    bridged = True
                    bcml_merged = True
                elif switch_bnps and bridged:
                    staged.cleanup()
                    staged = stage_mod(switch_bnps[0], tmp_path / "stage_switch")
                    all_files = [p for p in sorted(staged.root.rglob("*")) if p.is_file()]
                    entries = [
                        classify_file(p, p.relative_to(staged.root).as_posix())
                        for p in all_files
                    ]

            dst_big_endian = target.platform == Platform.WIIU
            cross_platform = src_plat != target.platform

            result = ConversionResult(
                source_path=str(source_path),
                output_zip_path=str(out_zip),
                source_game=src_game.value,
                source_platform=src_plat.value,
                source_version=src_ver,
                target_game=target.game.value,
                target_platform=target.platform.value,
                target_version=target.version,
            )

            if bridged:
                result.source_platform = orig_src_plat.value
                if ukmm_summary:
                    result.warnings.append(
                        f"Deployed UKMM mod onto Switch ({ukmm_summary})."
                    )
                elif orig_src_plat == Platform.WIIU:
                    result.warnings.append(
                        "Wii U models/audio/havok converted with UBOTW-Converter (some effects/physics files are unsupported by it)."
                    )
                if bcml_merged:
                    if bnp_opt_names:
                        result.warnings.append(
                            f"Included {len(bnp_opt_names)} modular .bnp default option(s): {', '.join(bnp_opt_names)}."
                        )
                    result.warnings.append(
                        "Merged ActorInfo, Bootup.pack, Map Static, and RSTB with BCML."
                    )

            asset_warnings_count = 0
            total_items = max(1, len(all_files))
            base_pct = 82 if bridged else 12
            span_pct = 8 if bridged else 75

            for idx, (path, entry) in enumerate(zip(all_files, entries), 1):
                if idx == 1 or idx % 25 == 0 or idx == total_items:
                    pct = base_pct + int((idx / total_items) * span_pct)
                    _report(pct, f"Processing mod files ({idx}/{total_items})…")
                if bridged:
                    top = Path(entry.rel_path).parts[0]
                    if top in BNP_SKIP_ROOTS or Path(entry.rel_path).name.lower() in BNP_SKIP_NAMES:
                        continue
                    raw_b = path.read_bytes()
                    mapped = _remap_rel_path(entry.rel_path, src_plat, target.platform)
                    bridged_dest = out_stage / mapped
                    bridged_dest.parent.mkdir(parents=True, exist_ok=True)
                    bridged_dest.write_bytes(raw_b)
                    result.copied_files += 1
                    continue

                if entry.category == FileCategory.CODE_PATCH:
                    # Attempt Wii U Cemu patches.txt/.asm -> Switch ARM64 ExeFS .pchtxt translation
                    if (
                        src_game == Game.BOTW
                        and orig_src_plat == Platform.WIIU
                        and target.platform == Platform.SWITCH
                        and path.suffix.lower() in {".txt", ".asm"}
                        and "patch" in path.name.lower()
                    ):
                        try:
                            patch_txt = path.read_text(encoding="utf-8", errors="replace")
                            pt_rep = translate_cemu_patches_to_switch_pchtxt(
                                patch_txt,
                                mod_name=source_path.stem,
                                target_version=target.version,
                            )
                            total_tr = pt_rep.translated_hunks + pt_rep.llm_translated_hunks
                            if total_tr > 0:
                                pch_dest = out_stage / "exefs" / f"{source_path.stem}_{path.stem}.pchtxt"
                                pch_dest.parent.mkdir(parents=True, exist_ok=True)
                                pch_dest.write_text(pt_rep.pchtxt_content, encoding="utf-8")
                                result.converted_files += 1
                                result.warnings.append(
                                    f"Translated {total_tr} Wii U Cemu patch hunk(s) ({pt_rep.translated_hunks} deterministic, "
                                    f"{pt_rep.llm_translated_hunks} LLM) -> exefs/{pch_dest.name}."
                                )
                                result.warnings.extend(pt_rep.notes)
                                continue
                            result.warnings.extend(pt_rep.notes)
                        except Exception as exc:
                            result.warnings.append(f"Cemu patch translation failed for {entry.rel_path}: {exc}")
                    result.skipped_code_files += 1
                    result.warnings.append(f"Skipped code/executable patch: {entry.rel_path}")
                    continue

                # Skip Wii U Cemu rules.txt, .processed markers, and BCML 2.x metadata/logs when targeting Switch
                rel_parts_low = [pt.lower() for pt in Path(entry.rel_path).parts]
                if cross_platform and target.platform == Platform.SWITCH and (
                    Path(entry.rel_path).name.lower() in {"rules.txt", ".processed"}
                    or (bcml2_native and rel_parts_low and rel_parts_low[0] == "logs")
                ):
                    result.warnings.append(f"Skipped Wii U / BCML metadata: {entry.rel_path}")
                    continue

                # Skip 0-byte placeholder archives/binaries (e.g. empty Cemu AocMainField.pack stubs)
                if path.stat().st_size == 0 and path.suffix.lower() in {
                    ".pack", ".sarc", ".ssarc", ".sbactorpack", ".sbeventpack", ".sbfres", ".bfres", ".sbyml", ".smubin", ".sblarc"
                }:
                    result.warnings.append(f"Skipped empty 0-byte placeholder file: {entry.rel_path}")
                    continue

                mapped_rel = _remap_rel_path(entry.rel_path, src_plat, target.platform)
                dest_file = out_stage / mapped_rel
                dest_file.parent.mkdir(parents=True, exist_ok=True)

                raw_bytes = path.read_bytes()
                zstd_dict_used: str | None = None
                try:
                    if target.game == Game.TOTK and raw_bytes.startswith(ZSTD_MAGIC) and src_zctx is not None:
                        unwrapped, zstd_dict_used = src_zctx.decompress(raw_bytes, entry.rel_path)
                        comp = "zstd"
                    else:
                        unwrapped, comp = _unwrap_compression(raw_bytes)
                except Exception as exc:
                    result.warnings.append(f"Decompression skipped for {entry.rel_path} ({exc}); copied raw.")
                    dest_file.write_bytes(raw_bytes)
                    result.copied_files += 1
                    continue

                def _recompress(payload: bytes) -> bytes:
                    if comp == "zstd" and target.game == Game.TOTK and dst_zctx is not None:
                        return dst_zctx.compress(payload, mapped_rel, dict_name=zstd_dict_used)
                    return _wrap_compression(payload, comp)

                if unwrapped[:2] in {b"BY", b"YB"}:
                    already_target_endian = (unwrapped[:2] == b"BY") == dst_big_endian
                    if already_target_endian and not can_3way:
                        dest_file.write_bytes(raw_bytes)
                        result.copied_files += 1
                        continue
                    base_match = _resolve_vanilla_match(src_dump, entry.rel_path) if can_3way else None
                    dst_match = _resolve_vanilla_match(dst_dump, mapped_rel) if can_3way else None
                    if base_match and target.game == Game.TOTK and src_zctx is not None:
                        base_raw, _ = src_zctx.decompress(base_match.read_bytes(), entry.rel_path)
                    else:
                        base_raw = _unwrap_compression(base_match.read_bytes())[0] if base_match else None
                    if dst_match and target.game == Game.TOTK and dst_zctx is not None:
                        dst_raw, _ = dst_zctx.decompress(dst_match.read_bytes(), mapped_rel)
                    else:
                        dst_raw = _unwrap_compression(dst_match.read_bytes())[0] if dst_match else None
                    converted, did_3way, conflicts = _convert_byml_bytes(
                        unwrapped, dst_big_endian, base_raw=base_raw, target_raw=dst_raw
                    )
                    dest_file.write_bytes(_recompress(converted))
                    result.converted_files += 1
                    if did_3way:
                        result.merged_3way_files += 1
                    for c in conflicts:
                        result.warnings.append(f"Merge conflict in {entry.rel_path}: {c}")

                elif unwrapped[:4] == b"SARC":
                    already_target_endian = (
                        len(unwrapped) >= 8
                        and ((unwrapped[6:8] == b"\xfe\xff") == dst_big_endian)
                    )
                    if already_target_endian and not can_3way and not cross_platform:
                        dest_file.write_bytes(raw_bytes)
                        result.copied_files += 1
                        continue
                    base_match = _resolve_vanilla_match(src_dump, entry.rel_path) if can_3way else None
                    dst_match = _resolve_vanilla_match(dst_dump, mapped_rel) if can_3way else None
                    if base_match and target.game == Game.TOTK and src_zctx is not None:
                        base_sarc, _ = src_zctx.decompress(base_match.read_bytes(), entry.rel_path)
                    else:
                        base_sarc = _unwrap_compression(base_match.read_bytes())[0] if base_match else None
                    if dst_match and target.game == Game.TOTK and dst_zctx is not None:
                        dst_sarc, _ = dst_zctx.decompress(dst_match.read_bytes(), mapped_rel)
                    else:
                        dst_sarc = _unwrap_compression(dst_match.read_bytes())[0] if dst_match else None
                    converted, inner_merged = _convert_sarc_bytes(
                        unwrapped,
                        dst_big_endian,
                        result.warnings,
                        entry.rel_path,
                        base_raw=base_sarc,
                        target_raw=dst_sarc,
                    )
                    dest_file.write_bytes(_recompress(converted))
                    result.converted_files += 1
                    result.merged_3way_files += inner_merged

                elif unwrapped[:4] == b"RSTB" or entry.format_hint == "rstb":
                    if target.game == Game.TOTK:
                        dest_file.write_bytes(raw_bytes)
                        result.copied_files += 1
                    else:
                        src_be = entry.endianness == Endianness.BIG or (src_plat == Platform.WIIU and entry.endianness == Endianness.UNKNOWN)
                        converted = _convert_rstb_bytes(unwrapped, src_be, dst_big_endian)
                        dest_file.write_bytes(_recompress(converted))
                        result.converted_files += 1

                elif entry.category == FileCategory.BINARY_ASSET and cross_platform:
                    dest_file.write_bytes(raw_bytes)
                    result.copied_files += 1
                    asset_warnings_count += 1

                else:
                    dest_file.write_bytes(raw_bytes)
                    result.copied_files += 1

            # Apply BCML 2.x merge logs (packs.log, actorinfo.yml, deepmerge.yml) onto Switch vanilla
            if bcml2_native and target.game == Game.BOTW and target.platform == Platform.SWITCH:
                _report(83, "Applying BCML 2.x merge logs (packs, ActorInfo, deepmerge)…")
                apply_bcml2_logs(
                    staged.root,
                    out_stage,
                    dst_dump=dst_dump,
                    dst_dlc_dump=dst_dlc_dump,
                    dlc_tid=BOTW_DLC_TID,
                    warnings=result.warnings,
                )

            # Universal Wii U -> Switch asset pass for raw folders/zips AND BCML .bnp stragglers
            # (covers both base romfs/ and dlc/ trees for nested/top-level BFRES, Tex1/Tex2, BARS/BFSTM, BFLIM, and Havok)
            ran_asset_pass = bool(ukmm_summary)
            if (
                target.game == Game.BOTW
                and target.platform == Platform.SWITCH
                and orig_src_plat == Platform.WIIU
                and not ran_asset_pass
                and any(out_stage.rglob("*"))
                and bcml_available()
            ):
                _report(85, "Running Switch asset conversion pass (BFRES, BARS, BFLIM, Havok)…")
                pass_summary = convert_wiiu_assets_in_tree(
                    out_stage, dump_root=dst_dump, progress_cb=_report
                )
                result.warnings.append(f"Switch asset pass completed ({pass_summary}).")
                ran_asset_pass = True

            if asset_warnings_count and not ran_asset_pass:
                result.warnings.append(
                    f"{asset_warnings_count} binary asset(s) (BFRES/textures/audio) were copied as-is across "
                    f"{src_plat.value} -> {target.platform.value}; textures/shaders may require Switch-Toolbox/UKMM re-encoding."
                )

            # Load Switch vanilla donor VFXB shader pool once for EFTB -> VFXB particle translation
            donor_vfxb: bytes | None = None
            if target.game == Game.BOTW and target.platform == Platform.SWITCH and dst_dump is not None:
                donor_vfxb = load_donor_vfxb_from_dump(dst_dump)

            # Top-level Wii U -> Switch translation for loose EFTB particles, XLNK, audio configs, and BFLYT/BFLAN
            if target.game == Game.BOTW and target.platform == Platform.SWITCH:
                for out_f in sorted(out_stage.rglob("*")):
                    if not out_f.is_file():
                        continue
                    try:
                        unw, f_comp = _unwrap_compression(out_f.read_bytes())
                    except Exception:
                        continue
                    rel_c = out_f.relative_to(out_stage).as_posix()
                    if is_eftb(unw):
                        v_vfxb: bytes | None = None
                        v_match = _resolve_vanilla_match(dst_dump, rel_c, dlc_dump_root=dst_dlc_dump)
                        if v_match is not None:
                            try:
                                v_unw, _ = _unwrap_compression(v_match.read_bytes())
                                if is_vfxb(v_unw):
                                    v_vfxb = v_unw
                            except Exception:
                                v_vfxb = None
                        if v_vfxb is None and dst_dump is not None:
                            v_vfxb = find_matching_vanilla_vfxb(dst_dump, unw)
                        if v_vfxb is not None or donor_vfxb is not None:
                            try:
                                conv_v = convert_eftb_to_vfxb(
                                    unw, vanilla_vfxb=v_vfxb, donor_vfxb=donor_vfxb
                                )
                                out_f.write_bytes(_wrap_compression(conv_v, f_comp))
                                result.warnings.append(f"Converted Wii U EFTB -> Switch VFXB: {rel_c}")
                                continue
                            except Exception:
                                pass
                    elif is_audio_cfg_big_endian(unw) is True:
                        try:
                            out_f.write_bytes(
                                _wrap_compression(convert_audio_cfg_bytes(unw, False), f_comp)
                            )
                            result.warnings.append(f"Converted Big-Endian audio config to Switch LE: {rel_c}")
                            continue
                        except Exception:
                            pass
                    elif is_xlnk_big_endian(unw) is True:
                        try:
                            out_f.write_bytes(_wrap_compression(convert_xlnk_bytes(unw, False), f_comp))
                            result.warnings.append(f"Converted Big-Endian XLNK to Switch LE: {rel_c}")
                            continue
                        except Exception:
                            pass
                    elif is_layout_big_endian(unw) is True:
                        try:
                            conv_l = convert_layout_bytes(unw, False)
                            if is_layout_big_endian(conv_l) is False:
                                out_f.write_bytes(_wrap_compression(conv_l, f_comp))
                                result.warnings.append(f"Converted Big-Endian layout to Switch LE: {rel_c}")
                                continue
                        except Exception:
                            pass

            # Universal Switch crash-binary sweep (strip any genuinely unconvertible Wii U EFTB / 32-bit BE Havok)
            if target.game == Game.BOTW and target.platform == Platform.SWITCH:
                for out_f in sorted(out_stage.rglob("*")):
                    if not out_f.is_file():
                        continue
                    try:
                        unw, _ = _unwrap_compression(out_f.read_bytes())
                    except Exception:
                        continue
                    crash_reason = _is_unconverted_wiiu_crash_binary(unw)
                    if crash_reason:
                        rel_c = out_f.relative_to(out_stage).as_posix()
                        out_f.unlink()
                        result.warnings.append(
                            f"Removed unconverted {crash_reason} to prevent Switch crash: {rel_c}"
                        )

            # Repair Switch BFRES FVTX AttribArray/AttribDict order mismatches introduced by BfresLibrary
            if target.game == Game.BOTW and target.platform == Platform.SWITCH:
                _report(90, "Verifying & repairing Switch BFRES vertex attribute tables…")
                rep_files, rep_fvtx = repair_switch_bfres_tree(out_stage)
                if rep_files > 0:
                    result.warnings.append(
                        f"Repaired {rep_fvtx} scrambled Switch BFRES FVTX attribute table(s) across {rep_files} file(s)."
                    )

            # Sanitize all Switch SARCs (Pack/*.pack, Event/*.sbeventpack, Actor/Pack/*.sbactorpack across base + DLC)
            # for leftover Wii U BE BLAL/XLNK/FLYT/FLAN, EFTB effects, GX2 shaders, and missing Switch-only pack entries
            if target.game == Game.BOTW and target.platform == Platform.SWITCH:
                _report(91, "Sanitizing Pack/Event/Actor SARCs & UI layouts for Switch…")
                mod_romfs_root = out_stage / "romfs"
                sarc_targets: list[tuple[Path, bool]] = []
                for sp in sorted(out_stage.rglob("Pack/*.pack")):
                    if sp.is_file() and sp.stat().st_size > 0:
                        # Restore missing Switch vanilla resources (e.g. NX_NVN terrain, TitleBG/Remains *.Tex.sbfres)
                        # when converting a raw Wii U pack that replaced the entire pack instead of patching
                        sarc_targets.append((sp, orig_src_plat == Platform.WIIU and not bridged))
                for pattern in ("Event/*.sbeventpack", "Actor/Pack/*.sbactorpack"):
                    for sp in sorted(out_stage.rglob(pattern)):
                        if sp.is_file() and sp.stat().st_size > 0:
                            sarc_targets.append((sp, False))
                for sp, restore_missing in sarc_targets:
                    rel_sarc = sp.relative_to(out_stage).as_posix()
                    v_path = _resolve_vanilla_match(dst_dump, rel_sarc, dlc_dump_root=dst_dlc_dump)
                    v_bytes = None
                    if v_path is not None:
                        try:
                            v_bytes, _ = _unwrap_compression(v_path.read_bytes())
                        except Exception:
                            v_bytes = None
                    try:
                        raw_sp, sp_comp = _unwrap_compression(sp.read_bytes())
                    except Exception:
                        continue
                    if raw_sp[:4] == b"SARC":
                        fixed_sp, did_fix = _sanitize_switch_sarc(
                            raw_sp,
                            v_bytes,
                            result.warnings,
                            rel_sarc,
                            restore_missing_vanilla=restore_missing,
                            mod_romfs_root=mod_romfs_root if not rel_sarc.startswith("dlc/") else None,
                            donor_vfxb=donor_vfxb,
                        )
                        if did_fix:
                            sp.write_bytes(_wrap_compression(fixed_sp, sp_comp))

            # Mirror regional BotW language packs (EUen<->USen, EUfr<->USfr, EUes<->USes)
            if target.game == Game.BOTW:
                mod_pack_dir = out_stage / ("romfs" if target.platform == Platform.SWITCH else "content") / "Pack"
                _mirror_botw_language_packs(mod_pack_dir, result.warnings)

            # Pack loose MainField *_Static.smubin / *_TeraTree.sblwp into TitleBG.pack / AocMainField.pack on Switch
            # (fixes Cemu map mods like Hyrule Rebuilt that ship loose Static maps + 0-byte AocMainField.pack)
            if target.game == Game.BOTW and target.platform == Platform.SWITCH:
                base_romfs_dir = out_stage / "romfs"
                if dst_dump is not None and base_romfs_dir.is_dir():
                    _pack_loose_mainfield_statics(
                        base_romfs_dir,
                        "Pack/TitleBG.pack",
                        dst_dump / "Pack" / "TitleBG.pack",
                        result.warnings,
                        "Base MainField",
                    )
                dlc_romfs_dir_pack = out_stage / "dlc" / BOTW_DLC_TID / "romfs"
                if dst_dlc_dump is not None and dlc_romfs_dir_pack.is_dir():
                    van_amf = dst_dlc_dump / "Pack" / "AocMainField.pack"
                    if not van_amf.is_file():
                        van_amf = dst_dlc_dump / "0010" / "Pack" / "AocMainField.pack"
                    _pack_loose_mainfield_statics(
                        dlc_romfs_dir_pack,
                        "Pack/AocMainField.pack",
                        van_amf if van_amf.is_file() else None,
                        result.warnings,
                        "DLC MainField",
                    )

            # Upgrade Wii U 32-bit ActorInfo.product.sbyml instSize values to Switch 64-bit heap sizes
            if target.game == Game.BOTW and target.platform == Platform.SWITCH:
                van_actor_info = (dst_dump / "Actor" / "ActorInfo.product.sbyml") if dst_dump is not None else None
                for ai_path in sorted(out_stage.rglob("Actor/ActorInfo.product.sbyml")):
                    if ai_path.is_file():
                        _upgrade_switch_actor_info(
                            ai_path,
                            van_actor_info,
                            from_wiiu=(orig_src_plat == Platform.WIIU),
                            warnings=result.warnings,
                            romfs_dir=ai_path.parent.parent,
                            vanilla_romfs_dir=dst_dump,
                        )

            # Rebuild/grow BotW ResourceSizeTable.product.srsizetable if target dump is available
            # (always uses vanilla RSTB as floor so no entry is ever lost or shrunk)
            if target.game == Game.BOTW and dst_dump is not None:
                _report(94, "Rebuilding ResourceSizeTable (RSTB)…")
                base_rstb_path = dst_dump / "System" / "Resource" / "ResourceSizeTable.product.srsizetable"
                mod_root_dir = out_stage / ("romfs" if target.platform == Platform.SWITCH else "content")
                dlc_romfs_dir = out_stage / "dlc" / BOTW_DLC_TID / "romfs"
                if base_rstb_path.exists() and mod_root_dir.is_dir():
                    out_rstb_path = mod_root_dir / "System" / "Resource" / "ResourceSizeTable.product.srsizetable"
                    updated_entries = _rebuild_botw_rstb(
                        mod_root_dir=mod_root_dir,
                        base_rstb_path=base_rstb_path,
                        out_rstb_path=out_rstb_path,
                        big_endian=dst_big_endian,
                        dlc_romfs_dir=dlc_romfs_dir if dlc_romfs_dir.is_dir() else None,
                        vanilla_romfs_dir=dst_dump,
                        vanilla_dlc_romfs_dir=dst_dlc_dump,
                        merge_existing_rstb=(orig_src_plat == target.platform or bridged),
                    )
                    result.warnings.append(f"Rebuilt RSTB on vanilla floor (+{updated_entries} grown entries).")

            # Rebuild TotK ResourceSizeTable.Product.<ver>.rsizetable.zs on vanilla floor
            if target.game == Game.TOTK and dst_dump is not None and dst_zctx is not None:
                _report(94, "Rebuilding TotK ResourceSizeTable (RESTBL)…")
                mod_romfs = out_stage / "romfs"
                if mod_romfs.is_dir():
                    totk_updated = rebuild_totk_restbl(
                        mod_romfs_dir=mod_romfs,
                        dst_dump_romfs=dst_dump,
                        target_version=target.version,
                        zctx=dst_zctx,
                    )
                    if totk_updated > 0:
                        result.warnings.append(
                            f"Rebuilt TotK RESTBL for v{target.version} (+{totk_updated} grown entries)."
                        )

            # Post-conversion deterministic validation check
            _report(96, "Validating converted output integrity…")
            val_report = validate_output_tree(
                out_stage, target.game, target.platform, totk_zctx=dst_zctx
            )
            result.validation_passed = val_report.passed
            result.validation_issues = val_report.issues
            if not val_report.passed:
                result.warnings.append(
                    f"Validation flagged {len(val_report.issues)} issue(s); inspect log before playing."
                )

            out_files_final = [f for f in sorted(out_stage.rglob("*")) if f.is_file()]
            if not out_files_final and result.skipped_code_files > 0:
                raise ValueError(
                    f"This mod only contains Wii U PowerPC code/codecave patches "
                    f"({result.skipped_code_files} skipped) and no convertible game assets. "
                    "Set GEMINI_API_KEY or ZMC_LLM_CMD to lift codecaves, or port manually."
                )

            _report(97, f"Packing {out_zip.name}…")
            with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for out_file in out_files_final:
                    zf.write(out_file, out_file.relative_to(out_stage).as_posix())

            _report(100, "Conversion complete!")
            return result
        finally:
            staged.cleanup()


def convert_mods_batch(
    source_paths: Sequence[Path],
    target: ConversionTarget,
    output_dir: Path,
    source_override: ConversionTarget | None = None,
    dumps_config_path: Path | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
    item_start_cb: Callable[[int, int, Path], None] | None = None,
    item_done_cb: Callable[[int, int, BatchItemResult], None] | None = None,
    stop_check: Callable[[], bool] | None = None,
) -> BatchConversionResult:
    """Convert multiple mod archives or folders sequentially into `output_dir`.

    Isolates failures per mod so one bad archive does not abort the rest of the batch,
    deduplicates output filenames when multiple inputs share a stem, and scales progress
    smoothly from 0..100 across the whole batch.
    """
    paths = [Path(p) for p in source_paths]
    total = len(paths)
    items: list[BatchItemResult] = []
    succeeded = 0
    failed = 0
    cancelled = False
    used_names: dict[str, int] = {}

    if total == 0:
        if progress_cb is not None:
            progress_cb(100, "Nothing to convert.")
        return BatchConversionResult(total=0, succeeded=0, failed=0, cancelled=False, items=[])

    for idx, src in enumerate(paths):
        if stop_check is not None and stop_check():
            cancelled = True
            break

        if item_start_cb is not None:
            item_start_cb(idx, total, src)

        base_stem = src.stem
        seen_n = used_names.get(base_stem, 0) + 1
        used_names[base_stem] = seen_n
        unique_stem = base_stem if seen_n == 1 else f"{base_stem}_{seen_n}"
        out_name = f"{unique_stem}_{target.game.value}_{target.platform.value}_{target.version}.zip"

        prefix = f"[{idx + 1}/{total}] {src.name}: " if total > 1 else ""
        span_start = (idx * 100.0) / total
        span_width = 100.0 / total

        def _scaled_progress(pct: int, msg: str, _s: float = span_start, _w: float = span_width, _pre: str = prefix) -> None:
            if progress_cb is None:
                return
            if pct < 0:
                overall = int(_s) if idx > 0 else -1
            else:
                clamped = max(0, min(100, pct))
                overall = min(99 if idx + 1 < total else 100, int(round(_s + (_w * clamped) / 100.0)))
            progress_cb(overall, f"{_pre}{msg}")

        try:
            res = convert_mod(
                source_path=src,
                target=target,
                output_dir=output_dir,
                source_override=source_override,
                dumps_config_path=dumps_config_path,
                progress_cb=_scaled_progress,
                output_name=out_name,
            )
            item = BatchItemResult(source_path=str(src), ok=True, result=res)
            succeeded += 1
        except Exception as exc:
            item = BatchItemResult(source_path=str(src), ok=False, error=str(exc))
            failed += 1

        items.append(item)
        if item_done_cb is not None:
            item_done_cb(idx, total, item)

    if progress_cb is not None:
        if cancelled:
            progress_cb(
                int(round((len(items) * 100.0) / total)),
                f"Batch cancelled ({succeeded}/{total} converted).",
            )
        else:
            progress_cb(
                100,
                f"Batch complete: {succeeded}/{total} converted"
                + (f", {failed} failed" if failed else "")
                + ".",
            )

    return BatchConversionResult(
        total=total,
        succeeded=succeeded,
        failed=failed,
        cancelled=cancelled,
        items=items,
    )
