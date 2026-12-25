"""60 FPS ExeFS patch for BotW Switch 1.5.0 (NSO BID 16A91992BBA71201E98756F3BC8F5D2F).

Sets nvnWindowSetPresentInterval(window, 1) (60 FPS) in sead::Graphics::setVBlankWaitInterval
and passes interval=1 into ksys::VFR::updateInterval(1) so BotW's built-in Variable Frame Rate
manager scales delta-time by 0.5x (exact 1.0x real-time gameplay speed at 60 FPS) without
touching Framework::mainLoop_ boot state machines.
"""

from __future__ import annotations

import struct
from pathlib import Path

BUILD_ID = "16A91992BBA71201E98756F3BC8F5D2F"
MOD_NAME = "botw_60fps_1.5.0"

# (offset without NSO header, vanilla u32 instruction, patched u32 instruction, comment)
PATCH_SITES: tuple[tuple[int, int, int, str], ...] = (
    (0x00B00228, 0x12001C21, 0x52800021, "Graphics::setVBlankWaitInterval: mov w1, #1 (nvnWindowSetPresentInterval=1)"),
    (0x00F3F124, 0x2A0003E1, 0x52800021, "VFR::updateInterval caller 1: mov w1, #1 (0.5x delta at 60 FPS)"),
    (0x0089B7E4, 0x2A0003E1, 0x52800021, "VFR::updateInterval caller 2: mov w1, #1 (0.5x delta at 60 FPS)"),
)


def build_pchtxt() -> str:
    """Generate the IPSwitch .pchtxt for BotW Switch 1.5.0 60 FPS."""
    lines = [
        f"@nsobid-{BUILD_ID}",
        "@flag offset_shift 0x100",
        "// BotW 1.5.0 60 FPS (nvnWindowSetPresentInterval=1 + ksys::VFR interval=1)",
        "@enabled",
    ]
    for off, _van, patched, _desc in PATCH_SITES:
        le_hex = struct.pack("<I", patched).hex().upper()
        lines.append(f"{off:08X} {le_hex}")
    return "\n".join(lines + ["@stop", ""])


def install_60fps(load_title_dir: Path) -> Path:
    """Write the 60 FPS ExeFS patch mod under Eden's load/<title id>/ directory."""
    out = Path(load_title_dir) / MOD_NAME / "exefs" / "1.5.0.pchtxt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_pchtxt(), encoding="utf-8")
    return out
