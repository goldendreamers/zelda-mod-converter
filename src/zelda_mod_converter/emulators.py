"""Multi-emulator detection and mod installation (Eden, Ryujinx, Citron, Sudachi, Yuzu, Suyu, Torzu, Cemu)."""

from __future__ import annotations

import os
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .models import Game, Platform

BOTW_BASE_TID = "01007EF00011E000"
BOTW_DLC_TID = "01007EF00011F001"
TOTK_BASE_TID = "0100F2C0115B6000"

TITLE_IDS: dict[Game, str] = {
    Game.BOTW: BOTW_BASE_TID,
    Game.TOTK: TOTK_BASE_TID,
}

BOTW_WIIU_TITLE_IDS = "00050000101C9300,00050000101C9400,00050000101C9500"


@dataclass(frozen=True, slots=True)
class EmulatorSpec:
    """Describes a supported emulator and how it stores game mods."""

    id: str
    name: str
    platform: Platform
    layout: str  # "yuzu_load" | "ryujinx" | "cemu_graphicpacks" | "atmosphere"
    env_var: str
    badge: str = "Switch"


EMULATORS: tuple[EmulatorSpec, ...] = (
    EmulatorSpec("eden", "Eden", Platform.SWITCH, "yuzu_load", "ZMC_EDEN_DIR", "Switch"),
    EmulatorSpec("ryujinx", "Ryujinx / Ryubing", Platform.SWITCH, "ryujinx", "ZMC_RYUJINX_DIR", "Switch"),
    EmulatorSpec("kenji-nx", "Kenji-NX", Platform.SWITCH, "ryujinx", "ZMC_KENJI_NX_DIR", "Switch"),
    EmulatorSpec("citron", "Citron / Citron Neo", Platform.SWITCH, "yuzu_load", "ZMC_CITRON_DIR", "Switch"),
    EmulatorSpec("sudachi", "Sudachi", Platform.SWITCH, "yuzu_load", "ZMC_SUDACHI_DIR", "Switch"),
    EmulatorSpec("yuzu", "Yuzu", Platform.SWITCH, "yuzu_load", "ZMC_YUZU_DIR", "Switch"),
    EmulatorSpec("suyu", "Suyu", Platform.SWITCH, "yuzu_load", "ZMC_SUYU_DIR", "Switch"),
    EmulatorSpec("torzu", "Torzu", Platform.SWITCH, "yuzu_load", "ZMC_TORZU_DIR", "Switch"),
    EmulatorSpec("eglantine", "Eglantine", Platform.SWITCH, "yuzu_load", "ZMC_EGLANTINE_DIR", "Switch 2"),
    EmulatorSpec("lichii", "Lichii", Platform.SWITCH, "yuzu_load", "ZMC_LICHII_DIR", "Switch 2"),
    EmulatorSpec("dozer", "Dozer", Platform.SWITCH, "yuzu_load", "ZMC_DOZER_DIR", "Switch 2"),
    EmulatorSpec("nexo2", "NeXo2", Platform.SWITCH, "yuzu_load", "ZMC_NEXO2_DIR", "Switch 2"),
    EmulatorSpec("cemu", "Cemu", Platform.WIIU, "cemu_graphicpacks", "ZMC_CEMU_DIR", "Wii U"),
    EmulatorSpec("atmosphere", "Atmosphère (Switch SD)", Platform.SWITCH, "atmosphere", "ZMC_ATMOSPHERE_SD", "Switch SD"),
)

EMULATOR_BY_ID: dict[str, EmulatorSpec] = {spec.id: spec for spec in EMULATORS}


def _candidate_base_dirs(emulator_id: str) -> list[Path]:
    """Return OS-appropriate base data/config directories for an emulator."""
    home = Path.home()
    appdata = Path(os.environ["APPDATA"]) if os.environ.get("APPDATA") else None
    spec = EMULATOR_BY_ID[emulator_id]

    candidates: list[Path] = []
    env_override = os.environ.get(spec.env_var)
    if env_override:
        candidates.append(Path(env_override).expanduser())

    if emulator_id == "eden":
        candidates.extend([
            home / ".local" / "share" / "eden",
            home / ".var" / "app" / "dev.eden_emu.eden" / "data" / "eden",
            home / "Library" / "Application Support" / "eden",
        ])
        if appdata:
            candidates.append(appdata / "eden")
    elif emulator_id == "ryujinx":
        candidates.extend([
            home / ".config" / "Ryujinx",
            home / ".local" / "share" / "Ryujinx",
            home / ".var" / "app" / "io.github.ryubing.Ryujinx" / "config" / "Ryujinx",
            home / ".var" / "app" / "org.ryujinx.Ryujinx" / "config" / "Ryujinx",
            home / "Library" / "Application Support" / "Ryujinx",
        ])
        if appdata:
            candidates.append(appdata / "Ryujinx")
    elif emulator_id == "kenji-nx":
        candidates.extend([
            home / ".config" / "Kenji-NX",
            home / ".local" / "share" / "Kenji-NX",
            home / ".var" / "app" / "io.github.kenji_nx.KenjiNX" / "config" / "Kenji-NX",
            home / "Library" / "Application Support" / "Kenji-NX",
        ])
        if appdata:
            candidates.append(appdata / "Kenji-NX")
    elif emulator_id == "atmosphere":
        for mount_root in (Path("/Volumes"), Path("/run/media"), Path("/media")):
            if mount_root.is_dir():
                try:
                    for sub in mount_root.iterdir():
                        if (sub / "atmosphere").is_dir():
                            candidates.append(sub)
                        elif sub.is_dir():
                            for nested in sub.iterdir():
                                if (nested / "atmosphere").is_dir():
                                    candidates.append(nested)
                except OSError:
                    pass
    elif emulator_id == "citron":
        candidates.extend([
            home / ".local" / "share" / "citron",
            home / ".local" / "share" / "citron-neo",
            home / ".var" / "app" / "org.citron_emu.citron" / "data" / "citron",
            home / "Library" / "Application Support" / "citron",
            home / "Library" / "Application Support" / "citron-neo",
        ])
        if appdata:
            candidates.extend([appdata / "citron", appdata / "citron-neo"])
    elif emulator_id == "eglantine":
        candidates.extend([
            home / ".local" / "share" / "eglantine",
            home / ".config" / "eglantine",
            home / "Library" / "Application Support" / "eglantine",
        ])
        if appdata:
            candidates.append(appdata / "eglantine")
    elif emulator_id == "lichii":
        candidates.extend([
            home / ".local" / "share" / "lichii",
            home / ".config" / "lichii",
            home / "Library" / "Application Support" / "lichii",
        ])
        if appdata:
            candidates.append(appdata / "lichii")
    elif emulator_id == "dozer":
        candidates.extend([
            home / ".local" / "share" / "dozer",
            home / ".config" / "dozer",
            home / "Library" / "Application Support" / "dozer",
        ])
        if appdata:
            candidates.append(appdata / "dozer")
    elif emulator_id == "nexo2":
        candidates.extend([
            home / ".local" / "share" / "nexo2",
            home / ".config" / "nexo2",
            home / "Library" / "Application Support" / "nexo2",
        ])
        if appdata:
            candidates.append(appdata / "nexo2")
    elif emulator_id == "sudachi":
        candidates.extend([
            home / ".local" / "share" / "sudachi",
            home / "Library" / "Application Support" / "sudachi",
        ])
        if appdata:
            candidates.append(appdata / "sudachi")
    elif emulator_id == "yuzu":
        candidates.extend([
            home / ".local" / "share" / "yuzu",
            home / ".var" / "app" / "org.yuzu_emu.yuzu" / "data" / "yuzu",
            home / "Library" / "Application Support" / "yuzu",
        ])
        if appdata:
            candidates.append(appdata / "yuzu")
    elif emulator_id == "suyu":
        candidates.extend([
            home / ".local" / "share" / "suyu",
            home / ".var" / "app" / "dev.suyu_emu.suyu" / "data" / "suyu",
            home / "Library" / "Application Support" / "suyu",
        ])
        if appdata:
            candidates.append(appdata / "suyu")
    elif emulator_id == "torzu":
        candidates.extend([
            home / ".local" / "share" / "torzu",
            home / "Library" / "Application Support" / "torzu",
        ])
        if appdata:
            candidates.append(appdata / "torzu")
    elif emulator_id == "cemu":
        candidates.extend([
            home / ".local" / "share" / "Cemu",
            home / ".var" / "app" / "info.cemu.Cemu" / "data" / "Cemu",
            home / "Library" / "Application Support" / "Cemu",
            home / ".config" / "Cemu",
        ])
        if appdata:
            candidates.append(appdata / "Cemu")

    return candidates


def find_emulator_base_dir(emulator_id: str) -> Path | None:
    """Locate an installed emulator's base data/config directory if it exists."""
    key = emulator_id.strip().lower()
    if key not in EMULATOR_BY_ID:
        raise ValueError(
            f"Unknown emulator '{emulator_id}'. Supported: {', '.join(EMULATOR_BY_ID)}."
        )
    for cand in _candidate_base_dirs(key):
        if cand.exists() and cand.is_dir():
            return cand
    return None


def find_emulator_mod_dir(emulator_id: str, game: Game, base_dir: Path | None = None) -> Path | None:
    """Return the target mod directory for (emulator_id, game), or None if emulator is not installed."""
    key = emulator_id.strip().lower()
    spec = EMULATOR_BY_ID.get(key)
    if spec is None:
        raise ValueError(
            f"Unknown emulator '{emulator_id}'. Supported: {', '.join(EMULATOR_BY_ID)}."
        )
    root = base_dir if base_dir is not None else find_emulator_base_dir(key)
    if root is None:
        return None

    if spec.layout == "yuzu_load":
        tid = TITLE_IDS.get(game)
        if not tid:
            return None
        return root / "load" / tid
    if spec.layout == "ryujinx":
        tid = TITLE_IDS.get(game)
        if not tid:
            return None
        return root / "mods" / "contents" / tid.lower()
    if spec.layout == "cemu_graphicpacks":
        return root / "graphicPacks"
    if spec.layout == "atmosphere":
        tid = TITLE_IDS.get(game)
        if not tid:
            return None
        return root / "atmosphere" / "contents" / tid
    return None


def detect_emulators(platform: Platform | None = None) -> list[tuple[EmulatorSpec, Path | None]]:
    """Return [(spec, detected_base_dir_or_None)] filtered optionally by platform."""
    out: list[tuple[EmulatorSpec, Path | None]] = []
    for spec in EMULATORS:
        if platform is not None and spec.platform != platform:
            continue
        out.append((spec, find_emulator_base_dir(spec.id)))
    return out


def pick_default_emulator(platform: Platform) -> EmulatorSpec | None:
    """Return the first detected emulator supporting `platform`, or None."""
    for spec, base in detect_emulators(platform):
        if base is not None:
            return spec
    return None


def _archive_stale_botw_dlc(dlc_parent: Path, dlc_tid: str, current_mod_name: str) -> None:
    """Move other mods' BotW DLC overlays aside so Switch emulators don't mount stale files."""
    dlc_root = dlc_parent / dlc_tid
    if not dlc_root.is_dir():
        return
    disabled_root = dlc_parent / f"{dlc_tid}_disabled"
    for item in list(dlc_root.iterdir()):
        if item.name == current_mod_name:
            shutil.rmtree(item, ignore_errors=True)
        elif item.is_dir():
            disabled_root.mkdir(parents=True, exist_ok=True)
            dst_bak = disabled_root / item.name
            if dst_bak.exists():
                shutil.rmtree(dst_bak, ignore_errors=True)
            shutil.move(str(item), str(dst_bak))


def _safe_target(dest_root: Path, rel_path: Path) -> Path:
    resolved_root = dest_root.resolve()
    target = (resolved_root / rel_path).resolve()
    if not target.is_relative_to(resolved_root):
        raise ValueError(f"Unsafe zip member path: {rel_path}")
    return target


def _make_cemu_rules_txt(mod_name: str) -> str:
    clean_name = mod_name.replace('"', "'")
    return (
        "[Definition]\n"
        f"titleIds = {BOTW_WIIU_TITLE_IDS}\n"
        f"name = {clean_name}\n"
        f'path = "The Legend of Zelda: Breath of the Wild/Mods/{clean_name}"\n'
        "description = Converted and installed with Zelda Mod Converter\n"
        "version = 7\n"
    )


def install_zip_to_emulator(
    zip_path: Path,
    game: Game,
    platform: Platform,
    emulator_id: str = "auto",
    mod_name: str | None = None,
    custom_base_dir: Path | None = None,
) -> tuple[EmulatorSpec, Path]:
    """Install a converted mod .zip into the chosen (or auto-detected) emulator."""
    key = emulator_id.strip().lower()
    if key == "auto":
        picked = pick_default_emulator(platform)
        if picked is None:
            names = ", ".join(s.name for s in EMULATORS if s.platform == platform)
            raise FileNotFoundError(
                f"No installed {platform.value} emulator found (checked: {names})."
            )
        spec = picked
    else:
        spec = EMULATOR_BY_ID.get(key)
        if spec is None:
            raise ValueError(
                f"Unknown emulator '{emulator_id}'. Supported: auto, {', '.join(EMULATOR_BY_ID)}."
            )
        if spec.platform != platform:
            raise ValueError(
                f"{spec.name} is a {spec.platform.value} emulator and cannot install a {platform.value} mod."
            )

    if game == Game.TOTK and spec.platform == Platform.WIIU:
        raise ValueError("Tears of the Kingdom is Switch-only and cannot be installed to Cemu.")

    mod_dir = find_emulator_mod_dir(spec.id, game, base_dir=custom_base_dir)
    if mod_dir is None:
        raise FileNotFoundError(
            f"Could not find {spec.name} data directory on this system "
            f"(set {spec.env_var} or run {spec.name} once first)."
        )

    name = mod_name or zip_path.stem
    dest_dir = mod_dir / name
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    if spec.layout in {"yuzu_load", "ryujinx"}:
        dlc_tid = BOTW_DLC_TID.lower() if spec.layout == "ryujinx" else BOTW_DLC_TID
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = zf.namelist()
            has_own_dlc = any(
                len(Path(m).parts) > 2 and Path(m).parts[0] == "dlc"
                for m in members
            )
            is_major_standalone = any(
                m.endswith((
                    "Actor/ActorInfo.product.sbyml",
                    "Pack/Bootup.pack",
                    "Pack/TitleBG.pack",
                ))
                or "/Map/" in m
                or "/Pack/Dungeon" in m
                for m in members
            )
            # Only move other mods' BotW DLC overlays aside if this mod brings its own DLC
            # or is a major standalone mod (never wipe an active mod's DLC when installing a small patch).
            if game == Game.BOTW and (has_own_dlc or is_major_standalone):
                _archive_stale_botw_dlc(mod_dir.parent, dlc_tid, name)

            for member in members:
                parts = Path(member).parts
                if parts and parts[0] == "dlc" and len(parts) > 2:
                    sub_tid = parts[1].lower() if spec.layout == "ryujinx" else parts[1]
                    dlc_dest = mod_dir.parent / sub_tid / name
                    target_path = _safe_target(dlc_dest, Path(*parts[2:]))
                else:
                    target_path = _safe_target(dest_dir, Path(member))
                if member.endswith("/"):
                    target_path.mkdir(parents=True, exist_ok=True)
                    continue
                if target_path.parent.is_file():
                    target_path.parent.unlink()
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(zf.read(member))
        return spec, dest_dir

    if spec.layout == "cemu_graphicpacks":
        has_rules = False
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.namelist():
                target_path = _safe_target(dest_dir, Path(member))
                if member.endswith("/"):
                    target_path.mkdir(parents=True, exist_ok=True)
                    continue
                if Path(member).name.lower() == "rules.txt" and len(Path(member).parts) == 1:
                    has_rules = True
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(zf.read(member))
        if not has_rules:
            (dest_dir / "rules.txt").write_text(_make_cemu_rules_txt(name), encoding="utf-8")
        return spec, dest_dir

    if spec.layout == "atmosphere":
        # Atmosphère installs directly into atmosphere/contents/<TID>/romfs/...
        dest_dir = mod_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.namelist():
                parts = Path(member).parts
                if parts and parts[0] == "dlc" and len(parts) > 2:
                    dlc_dest = mod_dir.parent / parts[1]
                    target_path = _safe_target(dlc_dest, Path(*parts[2:]))
                else:
                    target_path = _safe_target(dest_dir, Path(member))
                if member.endswith("/"):
                    target_path.mkdir(parents=True, exist_ok=True)
                    continue
                if target_path.parent.is_file():
                    target_path.parent.unlink()
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(zf.read(member))
        return spec, dest_dir

    raise ValueError(f"Unsupported emulator layout: {spec.layout}")
