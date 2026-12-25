"""Experimental BotW Switch 1.5.0 bigger-heap ExeFS patch (needs 8 GB DRAM)."""

import struct
from pathlib import Path

BUILD_ID = "16A91992BBA71201E98756F3BC8F5D2F"
MOD_NAME = "botw_extended_memory_1.5.0"
# (offset without NSO header, register, vanilla size)
SITES = (
    (0x7D5FB8, 0, 0xC3000000),   # nn::os::SetMemoryHeapSize argument
    (0x7D6064, 8, 0xC1000000),   # root heap size (heap size minus 32 MiB)
)
DEFAULT_EXTRA = 0x20000000  # 512 MiB


def movz_w_lsl16(reg: int, value: int) -> bytes:
    """Encode `movz wREG, #(value >> 16), lsl #16` as file bytes."""
    if value & 0xFFFF or not 0 < value <= 0xFFFF0000:
        raise ValueError(f"{value:#x} does not fit one MOVZ")
    return struct.pack("<I", 0x52A00000 | (value >> 16) << 5 | reg)


def build_pchtxt(extra: int = DEFAULT_EXTRA) -> str:
    if extra <= 0 or extra % 0x200000:
        raise ValueError("extra must be a positive multiple of 2 MiB")
    lines = [f"@nsobid-{BUILD_ID}", "@flag offset_shift 0x100",
             f"// heap +{extra >> 20} MiB", "@enabled"]
    lines += [f"{off:08X} {movz_w_lsl16(reg, size + extra).hex().upper()}" for off, reg, size in SITES]
    return "\n".join(lines + ["@stop", ""])


def install_extended_memory(load_title_dir: Path, extra: int = DEFAULT_EXTRA) -> Path:
    """Write the patch mod under Eden's load/<title id>/ directory."""
    out = Path(load_title_dir) / MOD_NAME / "exefs" / "1.5.0.pchtxt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_pchtxt(extra))
    return out
