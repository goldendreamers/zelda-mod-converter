"""Post-conversion sanity validator for BotW and TotK output packages."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import oead
import rstb

from .bfres_fix import find_switch_bfres_fmat_issues, find_switch_bfres_fvtx_mismatches
from .layout import find_switch_bflyt_tev_issues
from .models import Game, Platform
from .msbt import detect_animal_unit_speed_be
from .totk import RESTBL_MAGIC, RestblTable, TotkZstdContext
from .xlnk import is_xlnk_big_endian

YAZ0_MAGIC = b"Yaz0"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


@dataclass(slots=True)
class ValidationReport:
    passed: bool
    checked_files: int = 0
    issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _check_binary_for_platform(
    data: bytes,
    rel: str,
    target_platform: Platform,
    issues: list[str],
    depth: int = 0,
    switch_rstb: rstb.ResourceSizeTable | None = None,
) -> None:
    if data.startswith(YAZ0_MAGIC):
        try:
            data = bytes(oead.yaz0.decompress(data))
        except Exception as exc:
            issues.append(f"Corrupt Yaz0 stream: {rel} ({exc})")
            return

    if target_platform == Platform.SWITCH:
        if switch_rstb is not None and depth == 0 and not rel.lower().endswith(".srsizetable"):
            from .converter import _canonicalize_rstb_path

            rel_clean = rel[6:] if rel.startswith("romfs/") else rel
            if rel_clean.startswith("dlc/01007EF00011F001/romfs/"):
                rel_clean = "Aoc/0010/" + rel_clean[len("dlc/01007EF00011F001/romfs/") :]
            elif rel_clean.startswith("01007EF00011E000/romfs/"):
                rel_clean = rel_clean[len("01007EF00011E000/romfs/") :]
            elif rel_clean.startswith("01007EF00011F001/romfs/"):
                rel_clean = "Aoc/0010/" + rel_clean[len("01007EF00011F001/romfs/") :]
            canon_top = _canonicalize_rstb_path(rel_clean)
            top_rstb_sz = switch_rstb.get_size(canon_top)
            if 0 < top_rstb_sz < len(data):
                issues.append(
                    f"Undersized Switch RSTB entry ({top_rstb_sz:,} < {len(data):,}): {rel}"
                )

        if data[:2] == b"BY":
            issues.append(f"Big-Endian BYML leaked into Switch output: {rel}")
        elif data[:4] == b"SARC" and len(data) >= 8 and data[6:8] == b"\xfe\xff":
            issues.append(f"Big-Endian SARC leaked into Switch output: {rel}")
        elif data[:4] == b"FRES" and not data.startswith(b"FRES    "):
            issues.append(f"Big-Endian BFRES leaked into Switch output: {rel}")
        elif data.startswith(b"FRES    "):
            for mismatch in find_switch_bfres_fvtx_mismatches(data):
                issues.append(f"Scrambled Switch BFRES FVTX AttribDict: {rel} ({mismatch})")
            for mat_issue in find_switch_bfres_fmat_issues(data):
                issues.append(f"Invalid Switch BFRES FMAT: {rel} ({mat_issue})")
            if switch_rstb is not None and depth == 0:
                from .converter import _canonicalize_rstb_path, _parse_switch_bfres_rstb_counts

                counts = _parse_switch_bfres_rstb_counts(data)
                if counts is not None and counts[0] > 0:
                    m_cnt, shps, mats, _ = counts
                    rel_clean = rel[6:] if rel.startswith("romfs/") else rel
                    if rel_clean.startswith("dlc/01007EF00011F001/romfs/"):
                        rel_clean = "Aoc/0010/" + rel_clean[len("dlc/01007EF00011F001/romfs/") :]
                    elif rel_clean.startswith("01007EF00011E000/romfs/"):
                        rel_clean = rel_clean[len("01007EF00011E000/romfs/") :]
                    elif rel_clean.startswith("01007EF00011F001/romfs/"):
                        rel_clean = "Aoc/0010/" + rel_clean[len("01007EF00011F001/romfs/") :]
                    canon = _canonicalize_rstb_path(rel_clean)
                    entry_sz = switch_rstb.get_size(canon)
                    min_safe = len(data) + 30000 + 700 * m_cnt + 3500 * mats + 17000 * shps
                    if 0 < entry_sz < min_safe:
                        issues.append(
                            f"Undersized Switch BFRES RSTB entry ({entry_sz:,} < {min_safe:,} for "
                            f"{m_cnt} models/{shps} shapes/{mats} mats): {rel}"
                        )
        elif data[:4] == b"EFTB":
            issues.append(f"Wii U EFTB effect leaked into Switch output: {rel}")
        elif data[:6] == b"BLAL\xfe\xff":
            issues.append(f"Big-Endian BLAL leaked into Switch output: {rel}")
        elif data[:10] == b"MsgStdBn\xfe\xff":
            issues.append(f"Big-Endian MSBT leaked into Switch output: {rel}")
        elif data[:4] == b"\x00\x11\x22\x33":
            issues.append(f"Big-Endian Ecosystem (.sbeco) leaked into Switch output: {rel}")
        elif rel.lower().endswith("animalunitspeed.bin") and detect_animal_unit_speed_be(data) is True:
            issues.append(f"Big-Endian AnimalUnitSpeed.bin leaked into Switch output: {rel}")
        elif data[:6] in {b"AGST\xfe\xff", b"AROC\xfe\xff", b"AATN\xfe\xff", b"AACL\xfe\xff"}:
            issues.append(f"Big-Endian audio config ({data[:4].decode()}) leaked into Switch output: {rel}")
        elif is_xlnk_big_endian(data) is True:
            issues.append(f"Big-Endian XLNK leaked into Switch output: {rel}")
        elif data[:6] in {b"FLYT\xfe\xff", b"FLAN\xfe\xff"}:
            issues.append(f"Big-Endian layout leaked into Switch output: {rel}")
        elif data[:6] == b"FLYT\xff\xfe":
            tev_issues = find_switch_bflyt_tev_issues(data)
            if tev_issues:
                issues.append(
                    f"Unconverted Wii U TevMode in Switch BFLYT ({', '.join(tev_issues[:3])}): {rel}"
                )
        elif data[:4] == b"BARS" and len(data) >= 10 and (
            data[8:10] == b"\xfe\xff"
            or b"AMTA\xfe\xff" in data
            or b"FWAV\xfe\xff" in data
            or b"FSTP\xfe\xff" in data
        ):
            issues.append(f"Big-Endian BARS/audio leaked into Switch output: {rel}")
        elif data.startswith(b"W\xe0\xe0W\x10\xc0\xc0\x10") and len(data) >= 20 and data[16] == 4:
            issues.append(f"Wii U 32-bit BE Havok leaked into Switch output: {rel}")
        elif rel.lower().endswith(".bflim"):
            issues.append(f"Loose Wii U .bflim leaked into Switch output: {rel}")
        elif rel.lower().endswith((".gsh", ".bgsh")) or "cafe_cafe_gx2" in rel.lower():
            issues.append(f"Wii U GX2 hardware file leaked into Switch output: {rel}")
        elif rel.lower().startswith("romfs/aoc/"):
            issues.append(f"Unmapped Wii U aoc/ DLC path in Switch romfs: {rel}")
    elif target_platform == Platform.WIIU:
        if data[:2] == b"YB":
            issues.append(f"Little-Endian BYML leaked into Wii U output: {rel}")
        elif data[:4] == b"SARC" and len(data) >= 8 and data[6:8] == b"\xff\xfe":
            issues.append(f"Little-Endian SARC leaked into Wii U output: {rel}")

    # Parse check on BYML, RSTB, RESTBL, and SARC
    if data[:2] in {b"BY", b"YB"}:
        try:
            doc = oead.byml.from_binary(data)
        except Exception as exc:
            issues.append(f"Corrupt BYML: {rel} ({exc})")
        else:
            if target_platform == Platform.SWITCH and rel.lower().endswith("actor/actorinfo.product.sbyml"):
                if isinstance(doc, (dict, oead.byml.Hash)):
                    actors = doc.get("Actors", [])
                    hashes = doc.get("Hashes", [])
                    if len(actors) != len(hashes):
                        issues.append(
                            f"ActorInfo Actors/Hashes length mismatch ({len(actors)} vs {len(hashes)}): {rel}"
                        )
                    elif any(int(h) < 0 for h in hashes):
                        issues.append(f"ActorInfo Hashes contains negative signed integers (U32 stripped): {rel}")
                    sentinel_floors = {
                        "GameROMPlayer": 1_500_000,
                        "Weapon_Lsword_031": 115_000,
                        "Item_Material_03": 100_000,
                        "Enemy_Bokoblin_Junior": 700_000,
                        "TwnObj_Village_HatenoRock_A_01_Far": 72_000,
                    }
                    undersized = []
                    for a in actors:
                        nm = str(a.get("name", ""))
                        floor = sentinel_floors.get(nm)
                        if floor is not None and int(a.get("instSize", 0)) < floor:
                            undersized.append(f"{nm}={int(a.get('instSize', 0))}<{floor}")
                    if undersized:
                        issues.append(
                            f"Wii U 32-bit ActorInfo instSize leaked into Switch output ({', '.join(undersized)}): {rel}"
                        )
    elif data[:4] == b"RSTB":
        try:
            expected_be = target_platform == Platform.WIIU
            fmt = ">II" if expected_be else "<II"
            import struct as _struct

            crc_n, name_n = _struct.unpack_from(fmt, data, 4)
            if 12 + 8 * crc_n + 132 * name_n != len(data):
                issues.append(f"Wrong-endian or truncated RSTB: {rel}")
            else:
                tbl = rstb.ResourceSizeTable(data, be=expected_be)
                all_sizes = [*tbl.crc32_map.values(), *tbl.name_map.values()]
                max_sz = max([0, *all_sizes])
                if max_sz > 256 * 1024 * 1024:
                    issues.append(f"Corrupt/byte-swapped RSTB sizes (max={max_sz:,} bytes): {rel}")
                if target_platform == Platform.SWITCH:
                    unaligned = sum(1 for sz in all_sizes if sz % 8 != 0)
                    if unaligned:
                        issues.append(
                            f"Unaligned Switch RSTB entries ({unaligned} non-8-byte-aligned): {rel}"
                        )
                    wiiu_tex_names = [
                        nm for nm in tbl.name_map if nm.lower().endswith((".tex1.bfres", ".tex2.bfres"))
                    ]
                    if wiiu_tex_names:
                        issues.append(
                            f"Wii U .Tex1/.Tex2 entries leaked into Switch RSTB name_map ({len(wiiu_tex_names)}): {rel}"
                        )
        except Exception as exc:
            issues.append(f"Corrupt RSTB: {rel} ({exc})")
    elif data[:6] == RESTBL_MAGIC:
        try:
            RestblTable(data)
        except Exception as exc:
            issues.append(f"Corrupt TotK RESTBL: {rel} ({exc})")
    elif data[:8] == b"AAMP\x02\x00\x00\x00" and rel.lower().endswith((".bas", ".sbas")):
        try:
            from .converter import _bas_find_graph_issues

            pio = oead.aamp.ParameterIO.from_binary(data)
            bas_issues = _bas_find_graph_issues(pio)
            if bas_issues:
                issues.append(f"Corrupt/cyclic .bas animation graph ({bas_issues[0]}): {rel}")
        except Exception as exc:
            issues.append(f"Corrupt .bas AAMP: {rel} ({exc})")
    elif data[:4] == b"SARC" and depth < 3:
        try:
            sarc = oead.Sarc(data)
            for f in sarc.get_files():
                _check_binary_for_platform(bytes(f.data), f"{rel}/{f.name}", target_platform, issues, depth + 1)
        except Exception as exc:
            issues.append(f"Corrupt SARC: {rel} ({exc})")


def validate_output_tree(
    out_root: Path,
    target_game: Game,
    target_platform: Platform,
    totk_zctx: TotkZstdContext | None = None,
) -> ValidationReport:
    """Validate every file in an output mod directory for format & platform integrity."""
    issues: list[str] = []
    checked = 0
    zctx = totk_zctx or TotkZstdContext()

    switch_rstb: rstb.ResourceSizeTable | None = None
    if target_game == Game.BOTW and target_platform == Platform.SWITCH:
        for cand in (
            out_root / "romfs" / "System" / "Resource" / "ResourceSizeTable.product.srsizetable",
            out_root / "System" / "Resource" / "ResourceSizeTable.product.srsizetable",
            out_root / "01007EF00011E000" / "romfs" / "System" / "Resource" / "ResourceSizeTable.product.srsizetable",
        ):
            if cand.is_file():
                try:
                    raw_rt = cand.read_bytes()
                    if raw_rt.startswith(YAZ0_MAGIC):
                        raw_rt = bytes(oead.yaz0.decompress(raw_rt))
                    if raw_rt[:4] == b"RSTB":
                        switch_rstb = rstb.ResourceSizeTable(raw_rt, be=False)
                except Exception:
                    switch_rstb = None
                break

    for p in sorted(out_root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(out_root).as_posix()
        checked += 1
        raw = p.read_bytes()
        if raw.startswith(ZSTD_MAGIC):
            try:
                raw, _ = zctx.decompress(raw, rel)
            except Exception as exc:
                if target_game == Game.TOTK and not zctx.has_dicts():
                    continue
                issues.append(f"Corrupt Zstd file: {rel} ({exc})")
                continue
        _check_binary_for_platform(raw, rel, target_platform, issues, switch_rstb=switch_rstb)

    return ValidationReport(passed=not issues, checked_files=checked, issues=issues)
