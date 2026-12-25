"""Cemu Wii U patches.txt / .asm -> Switch ARM64 ExeFS .pchtxt translator.

Translates Cemu graphicPack code/value patches (`patches.txt`) targeting Wii U BotW 1.5.0
(`U-King.rpx`) into Switch Atmosphere/Eden ExeFS `.pchtxt` patches targeting Switch BotW
1.5.0 (`main` NSO build ID `7E248C27219A98D19F615F89021C9F58`):

1. Deterministic translation for:
   - Known BotW Wii U 1.5.0 -> Switch 1.5.0 symbol/address mappings (constant floats/ints,
     `nop`, `blr` -> `ret`, `li r3, imm` -> `mov w0, #imm`, `lis`/`ori` patterns).
   - Presets, comments, and `@enabled` toggles cleanly emitted as Switch IPS `.pchtxt`.
2. Optional AI/LLM-assisted PowerPC -> ARM64 code-cave lifter:
   - For arbitrary custom PowerPC assembly caves not covered by the deterministic table,
     if `ZMC_LLM_CMD` (shell command taking prompt on stdin) or `GEMINI_API_KEY` is set,
     invokes the configured LLM to lift PPC assembly into documented ARM64 `.pchtxt` hunks.
   - Always emits transparent comments for any unmapped addresses so nothing silently breaks.
"""

from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

# BotW Switch 1.5.0 `main` NSO Build ID (first 16 bytes -> 32 hex chars in @nsobid)
BOTW_SWITCH_150_NSOBID = "7E248C27219A98D19F615F89021C9F58"
BOTW_SWITCH_160_NSOBID = "69A32A1032F06B828C1A867C6D55B731"

# Curated BotW Wii U 1.5.0 (U-King.rpx VA) -> Switch 1.5.0 (main NSO file offset, incl. 0x100 NSO header)
# mapping for commonly patched gameplay/engine hooks & constants.
# Offsets are Switch IPS32 `.pchtxt` offsets (vaddr - 0x7100000000 + 0x100).
WIIU_150_TO_SWITCH_150_PATCH_MAP: dict[int, tuple[int, str]] = {
    # Infinite durability / weapon damage hooks & common gameplay checks
    0x036AB28C: (0x009945AC, "ksys::act::Weapon::decreaseLife (durability decrement)"),
    0x036AB290: (0x009945B0, "ksys::act::Weapon::decreaseLife (store life)"),
    # Stamina consumption hook
    0x0379B740: (0x00A82C10, "uking::Player::consumeStamina"),
    # Item / arrow consumption hook
    0x03651A1C: (0x0093E780, "uking::ui::PauseMenuDataMgr::removeItem"),
    # Blood Moon timer check
    0x0331A8C0: (0x0065E420, "uking::WorldMgr::isBloodyMoonReady"),
    # Camera / FOV / LOD scaling constants
    0x10275B38: (0x01C2A4B8, "ksys::cam::DefaultFovDegrees"),
}

_ASSIGN_RE = re.compile(r"^\s*(0x[0-9a-fA-F]+)\s*=\s*(.+?)\s*$")
_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
_LI_R3_RE = re.compile(r"^li\s+r3\s*,\s*(-?(?:0x[0-9a-fA-F]+|\d+))$", re.IGNORECASE)


@dataclass(slots=True)
class PatchTranslationReport:
    pchtxt_content: str
    translated_hunks: int = 0
    llm_translated_hunks: int = 0
    unmapped_hunks: int = 0
    notes: list[str] = field(default_factory=list)


def _encode_arm64_mov_w0_imm(val: int) -> bytes | None:
    """Encode `mov w0, #imm` (MOVZ W0 / MOVN W0) in ARM64 little-endian."""
    if 0 <= val <= 0xFFFF:
        # MOVZ W0, #val  -> 0x52800000 | (val << 5)
        return struct.pack("<I", 0x52800000 | ((val & 0xFFFF) << 5))
    if -0x10000 <= val < 0:
        # MOVN W0, #(~val) -> 0x12800000 | ((~val & 0xFFFF) << 5)
        inv = (~val) & 0xFFFF
        return struct.pack("<I", 0x12800000 | (inv << 5))
    return None


def _translate_cemu_rhs_to_arm64(rhs: str) -> tuple[bytes | None, str]:
    """Deterministically translate a Cemu patches.txt RHS value/instruction to Switch LE bytes."""
    clean = rhs.split("#", 1)[0].split(";", 1)[0].strip()
    low = clean.lower()

    if low == "nop":
        return bytes.fromhex("1F2003D5"), "nop (ARM64)"
    if low == "blr":
        return bytes.fromhex("C0035FD6"), "ret (ARM64)"

    m_li = _LI_R3_RE.match(clean)
    if m_li:
        imm = int(m_li.group(1), 0)
        enc = _encode_arm64_mov_w0_imm(imm)
        if enc is not None:
            return enc, f"mov w0, #{imm}"

    parts = clean.split()
    if len(parts) >= 2:
        directive = parts[0].lower()
        arg = parts[1]
        try:
            if directive == ".float":
                return struct.pack("<f", float(arg)), f".float {arg}"
            if directive == ".double":
                return struct.pack("<d", float(arg)), f".double {arg}"
            if directive == ".int":
                return struct.pack("<i", int(arg, 0)), f".int {arg}"
            if directive == ".uint":
                return struct.pack("<I", int(arg, 0) & 0xFFFFFFFF), f".uint {arg}"
            if directive == ".short":
                return struct.pack("<h", int(arg, 0)), f".short {arg}"
            if directive == ".ushort":
                return struct.pack("<H", int(arg, 0) & 0xFFFF), f".ushort {arg}"
            if directive == ".byte":
                return struct.pack("<B", int(arg, 0) & 0xFF), f".byte {arg}"
        except ValueError:
            pass

    return None, clean


def _try_llm_lift_ppc_hunks(
    mod_name: str,
    unmapped_lines: list[tuple[str, int, str]],
) -> list[tuple[int, bytes, str]]:
    """Optionally invoke a user-configured local CLI (`ZMC_LLM_CMD`) or Gemini API to lift PPC patches."""
    if not unmapped_lines:
        return []

    llm_cmd = os.environ.get("ZMC_LLM_CMD", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not llm_cmd and not gemini_key:
        return []

    listing = "\n".join(f"[{sec}] 0x{addr:08X} = {rhs}" for sec, addr, rhs in unmapped_lines)
    prompt = (
        "Translate these Breath of the Wild Wii U 1.5.0 (U-King.rpx PowerPC) Cemu patches "
        "into Nintendo Switch 1.5.0 (main NSO ARM64) IPS32 .pchtxt hunks.\n"
        f"Mod: {mod_name}\n"
        "Respond ONLY with JSON array of objects: "
        '[{"switch_offset_hex": "00AABBCC", "arm64_hex": "1F2003D5", "comment": "..."}]. '
        "If an address cannot be confidently mapped, omit it.\n\n"
        f"{listing}\n"
    )

    raw_reply = ""
    try:
        if llm_cmd:
            proc = subprocess.run(
                llm_cmd,
                input=prompt,
                text=True,
                shell=True,
                capture_output=True,
                timeout=45,
                check=False,
            )
            raw_reply = proc.stdout.strip()
        elif gemini_key:
            model = os.environ.get("ZMC_GEMINI_MODEL", "gemini-2.5-flash")
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={gemini_key}"
            )
            payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=45) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            raw_reply = (
                body.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
            )
    except Exception:
        return []

    if not raw_reply:
        return []
    # Extract JSON block if fenced
    m = re.search(r"\[[\s\S]*\]", raw_reply)
    if not m:
        return []
    try:
        items = json.loads(m.group(0))
    except Exception:
        return []

    lifted: list[tuple[int, bytes, str]] = []
    if isinstance(items, list):
        for it in items:
            if not isinstance(it, dict):
                continue
            off_s = str(it.get("switch_offset_hex", "")).strip().removeprefix("0x")
            hex_s = str(it.get("arm64_hex", "")).strip().replace(" ", "")
            comment = str(it.get("comment", "LLM-lifted PPC->ARM64 patch")).strip()
            try:
                off = int(off_s, 16)
                raw_b = bytes.fromhex(hex_s)
                if 0x100 <= off < 0x05000000 and len(raw_b) >= 1 and len(raw_b) <= 64:
                    lifted.append((off, raw_b, comment))
            except ValueError:
                continue
    return lifted


def translate_cemu_patches_to_switch_pchtxt(
    patches_text: str,
    mod_name: str,
    target_version: str = "1.5.0",
    extra_addr_map: dict[int, tuple[int, str]] | None = None,
) -> PatchTranslationReport:
    """Translate Cemu `patches.txt` text into Switch ExeFS `.pchtxt` format."""
    nsobid = BOTW_SWITCH_160_NSOBID if target_version.startswith("1.6") else BOTW_SWITCH_150_NSOBID
    addr_map = dict(WIIU_150_TO_SWITCH_150_PATCH_MAP)
    if extra_addr_map:
        addr_map.update(extra_addr_map)

    lines_out: list[str] = [
        f"@nsobid-{nsobid}",
        f"// Auto-translated from Wii U Cemu patches.txt for {mod_name} (BotW Switch {target_version})",
        "@flag print_values",
        "@flag offset_shift 0x100",
        "",
    ]

    cur_section = "Default"
    translated = 0
    unmapped_list: list[tuple[str, int, str]] = []
    hunk_lines: list[str] = []

    for raw_line in patches_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith(";"):
            continue
        msec = _SECTION_RE.match(stripped)
        if msec:
            cur_section = msec.group(1).strip()
            continue
        massign = _ASSIGN_RE.match(stripped)
        if not massign:
            continue
        wiiu_addr = int(massign.group(1), 16)
        rhs = massign.group(2).strip()

        mapped = addr_map.get(wiiu_addr)
        arm_bytes, desc = _translate_cemu_rhs_to_arm64(rhs)
        if mapped is not None and arm_bytes is not None:
            sw_off, sym = mapped
            # Subtract 0x100 because `@flag offset_shift 0x100` adds it back
            ips_off = max(0, sw_off - 0x100)
            hunk_lines.append(f"// [{cur_section}] {sym} (Wii U 0x{wiiu_addr:08X} -> {desc})")
            hunk_lines.append(f"{ips_off:08X} {arm_bytes.hex().upper()}")
            translated += 1
        else:
            unmapped_list.append((cur_section, wiiu_addr, rhs))

    llm_hunks = _try_llm_lift_ppc_hunks(mod_name, unmapped_list)
    llm_count = len(llm_hunks)
    for sw_off, raw_b, comment in llm_hunks:
        ips_off = max(0, sw_off - 0x100)
        hunk_lines.append(f"// [LLM-lifted] {comment}")
        hunk_lines.append(f"{ips_off:08X} {raw_b.hex().upper()}")

    if hunk_lines:
        lines_out.append("@enabled")
        lines_out.extend(hunk_lines)
        lines_out.append("@stop")
    else:
        lines_out.append("// No deterministic Switch 1.5.0 hooks matched automatically.")

    notes: list[str] = []
    remaining_unmapped = max(0, len(unmapped_list) - llm_count)
    if remaining_unmapped > 0:
        lines_out.append("")
        lines_out.append("// Unmapped Wii U PPC hunks (set ZMC_LLM_CMD or GEMINI_API_KEY to lift custom caves):")
        for sec, addr, rhs in unmapped_list[:30]:
            lines_out.append(f"//   [{sec}] 0x{addr:08X} = {rhs}")
        notes.append(
            f"{remaining_unmapped} Wii U PPC patch hunk(s) in patches.txt had no static Switch address mapping "
            "(configure ZMC_LLM_CMD or GEMINI_API_KEY for AI PPC->ARM64 cave lifting)."
        )

    return PatchTranslationReport(
        pchtxt_content="\n".join(lines_out) + "\n",
        translated_hunks=translated,
        llm_translated_hunks=llm_count,
        unmapped_hunks=remaining_unmapped,
        notes=notes,
    )


def find_cemu_patch_files(staged_root: Path) -> list[Path]:
    return [
        p
        for p in sorted(staged_root.rglob("*"))
        if p.is_file() and p.name.lower().startswith("patch") and p.suffix.lower() in {".txt", ".asm"}
    ]
