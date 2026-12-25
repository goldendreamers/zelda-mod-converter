"""CLI entrypoint for Zelda Mod Converter (zmc)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import load_dumps_config, write_default_config
from .converter import (
    BatchItemResult,
    ConversionResult,
    ConversionTarget,
    VERSION_PRESETS,
    _find_any_dump_root,
    _find_dump_root,
    convert_mod,
    convert_mods_batch,
)
from .emulators import EMULATORS, detect_emulators, install_zip_to_emulator
from .inspector import inspect_mod
from .ext_memory import install_extended_memory
from .fps60 import install_60fps
from .merger import merge_switch_mods
from .models import Game, ModReport
from .totk import TotkZstdContext
from .unpacker import stage_mod
from .validator import validate_output_tree


def _format_report_text(report: ModReport) -> str:
    """Render a human-readable inspection summary."""
    lines = [
        f"Source:   {report.source_path} ({report.package_kind})",
        f"Detected: {report.detected_game.value} / {report.detected_platform.value}",
        f"Files:    {report.total_files} ({report.total_bytes:,} bytes)",
        f"Data OK:  {'yes' if report.is_data_convertible else 'no'}",
        f"Code Mod: {'YES (manual port needed)' if report.has_code_patches else 'no'}",
    ]
    if report.counts_by_category:
        lines.append("Categories:")
        for cat, count in report.counts_by_category.items():
            lines.append(f"  - {cat}: {count}")
    if report.warnings:
        lines.append("Warnings:")
        for warning in report.warnings:
            lines.append(f"  ! {warning}")
    return "\n".join(lines)


def _cmd_inspect(args: argparse.Namespace) -> int:
    paths = [Path(p) for p in args.mod_paths]
    reports = [inspect_mod(p) for p in paths]
    if args.json:
        if len(reports) == 1:
            print(json.dumps(reports[0].to_dict(), indent=2))
        else:
            print(json.dumps([r.to_dict() for r in reports], indent=2))
    else:
        for idx, report in enumerate(reports):
            if idx > 0:
                print()
            print(_format_report_text(report))
    return 0


def _print_single_result(result: ConversionResult) -> None:
    print(f"Output:    {result.output_zip_path}")
    print(
        f"Converted: {result.converted_files} | Copied: {result.copied_files} | "
        f"3-way merged: {result.merged_3way_files} | Skipped code: {result.skipped_code_files} | "
        f"Validation: {'PASSED' if result.validation_passed else 'ISSUES FOUND'}"
    )
    for w in result.warnings:
        print(f"  ! {w}")
    for issue in result.validation_issues[:10]:
        print(f"  [VAL] {issue}")


def _cmd_convert(args: argparse.Namespace) -> int:
    target = ConversionTarget.parse(args.to)
    source_override = None if args.source == "auto" else ConversionTarget.parse(args.source)
    cfg_path = Path(args.config) if args.config else None
    source_paths = [Path(p) for p in args.mod_paths]
    install_emu = args.install or ("eden" if args.install_eden else None)
    custom_dir = Path(args.emulator_dir).expanduser() if args.emulator_dir else None

    if len(source_paths) == 1:
        result = convert_mod(
            source_path=source_paths[0],
            target=target,
            output_dir=Path(args.out_dir),
            source_override=source_override,
            dumps_config_path=cfg_path,
        )
        if args.json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            _print_single_result(result)
        if install_emu:
            spec, dest_dir = install_zip_to_emulator(
                Path(result.output_zip_path),
                game=target.game,
                platform=target.platform,
                emulator_id=install_emu,
                custom_base_dir=custom_dir,
            )
            if not args.json:
                print(f"Installed to {spec.name}: {dest_dir}")
        return 0

    def _on_item_start(idx: int, total: int, src: Path) -> None:
        if not args.json:
            print(f"\n=== [{idx + 1}/{total}] Converting {src.name} ===")

    def _on_item_done(idx: int, total: int, item: BatchItemResult) -> None:
        if item.ok and item.result is not None:
            if not args.json:
                _print_single_result(item.result)
            if install_emu:
                try:
                    spec, dest_dir = install_zip_to_emulator(
                        Path(item.result.output_zip_path),
                        game=target.game,
                        platform=target.platform,
                        emulator_id=install_emu,
                        custom_base_dir=custom_dir,
                    )
                    if not args.json:
                        print(f"Installed to {spec.name}: {dest_dir}")
                except Exception as exc:
                    if not args.json:
                        print(f"  ! Emulator install failed: {exc}", file=sys.stderr)
        elif not args.json:
            print(f"  [ERROR] {item.source_path}: {item.error}", file=sys.stderr)

    batch = convert_mods_batch(
        source_paths=source_paths,
        target=target,
        output_dir=Path(args.out_dir),
        source_override=source_override,
        dumps_config_path=cfg_path,
        item_start_cb=_on_item_start,
        item_done_cb=_on_item_done,
    )
    if args.json:
        print(json.dumps(batch.to_dict(), indent=2))
    else:
        print(
            f"\nBatch complete: {batch.succeeded}/{batch.total} succeeded"
            + (f", {batch.failed} failed" if batch.failed else "")
        )
    return 0 if batch.failed == 0 else 1


def _cmd_emulators(args: argparse.Namespace) -> int:
    rows = []
    for spec, base in detect_emulators():
        rows.append(
            {
                "id": spec.id,
                "name": spec.name,
                "platform": spec.platform.value,
                "badge": spec.badge,
                "layout": spec.layout,
                "detected": base is not None,
                "path": str(base) if base else None,
            }
        )
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for row in rows:
            status = f"DETECTED ({row['path']})" if row["detected"] else "not found"
            print(f"  {row['id']:<12} {row['name']:<24} [{row['badge']:<9}]  {status}")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    import tempfile

    target = ConversionTarget.parse(args.target)
    totk_zctx = None
    if target.game == Game.TOTK and args.config and Path(args.config).exists():
        cfg = load_dumps_config(Path(args.config))
        dump = _find_dump_root(cfg, target.game, target.platform, target.version) or _find_any_dump_root(
            cfg, target.game, target.platform
        )
        totk_zctx = TotkZstdContext(dump)
    with tempfile.TemporaryDirectory(prefix="zmc_val_") as td:
        staged = stage_mod(Path(args.mod_path), Path(td))
        try:
            report = validate_output_tree(staged.root, target.game, target.platform, totk_zctx=totk_zctx)
        finally:
            staged.cleanup()
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(f"Validation: {'PASSED' if report.passed else 'FAILED'} ({report.checked_files} files checked)")
        for issue in report.issues[:25]:
            print(f"  ! {issue}")
    return 0 if report.passed else 2


def _cmd_merge(args: argparse.Namespace) -> int:
    target = ConversionTarget.parse(args.target)
    cfg_path = Path(args.config) if args.config else None
    if cfg_path is not None and not cfg_path.exists():
        cfg_path = None
    paths = [Path(p) for p in args.mod_paths]
    res = merge_switch_mods(
        source_paths=paths,
        output_dir=Path(args.out_dir),
        target=target,
        merged_name=args.name,
        dumps_config_path=cfg_path,
    )
    emu_id = args.install or ("eden" if args.install_eden else None)
    installed_dest = None
    if emu_id:
        custom_dir = Path(args.emulator_dir) if args.emulator_dir else None
        spec, dest = install_zip_to_emulator(
            res.output_zip_path,
            target.game,
            target.platform,
            emulator_id=emu_id,
            custom_base_dir=custom_dir,
        )
        installed_dest = (spec.name, str(dest))
    if args.with_extended_memory:
        if args.target != "botw_switch_1.5.0":
            print("--with-extended-memory only supports botw_switch_1.5.0", file=sys.stderr)
        else:
            base = dest.parent if emu_id else Path(args.out_dir)
            patch = install_extended_memory(base)
            print(f"Extended memory patch (experimental, needs 8 GB DRAM): {patch}", file=sys.stderr)
    if args.with_60fps:
        if args.target != "botw_switch_1.5.0":
            print("--with-60fps only supports botw_switch_1.5.0", file=sys.stderr)
        else:
            base = dest.parent if emu_id else Path(args.out_dir)
            patch60 = install_60fps(base)
            print(f"Dynamic 60 FPS patch installed: {patch60}", file=sys.stderr)
    if args.json:
        payload = res.to_dict()
        if installed_dest:
            payload["installed_emulator"] = installed_dest[0]
            payload["installed_path"] = installed_dest[1]
        print(json.dumps(payload, indent=2))
    else:
        print(f"Merged {len(res.merged_mods)} mods -> {res.output_zip_path}")
        print(
            f"Files: {res.total_files} | SARCs merged: {res.merged_sarcs} | "
            f"ActorInfo edits: {res.merged_actorinfo_count} | RSTB entries: {res.merged_rstb_entries} | "
            f"DLC: {'yes' if res.has_dlc else 'no'}"
        )
        print(f"Validation: {'PASSED' if res.validation_passed else 'FAILED'}")
        for w in res.warnings:
            print(f"  ! {w}")
        for issue in res.validation_issues[:20]:
            print(f"  x {issue}")
        if installed_dest:
            print(f"Installed to {installed_dest[0]}: {installed_dest[1]}")
    return 0 if res.validation_passed else 2


def _cmd_init_config(args: argparse.Namespace) -> int:
    out_path = Path(args.output)
    created = write_default_config(out_path, overwrite=args.force)
    print(f"Created config template at {created}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build top-level CLI parser."""
    parser = argparse.ArgumentParser(
        prog="zmc",
        description="Inspect and convert BotW / TotK mods across versions and platforms.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="Inspect and classify one or more mod archives or folders.")
    p_inspect.add_argument("mod_paths", nargs="+", metavar="MOD_PATH", help="Path(s) to mod folder, .zip, or .bnp archive.")
    p_inspect.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_inspect.set_defaults(func=_cmd_inspect)

    presets = ", ".join(VERSION_PRESETS.keys())
    p_conv = sub.add_parser("convert", help="Convert one or more mods to a target platform/version.")
    p_conv.add_argument("mod_paths", nargs="+", metavar="MOD_PATH", help="Path(s) to mod folder, .zip, or .bnp archive.")
    p_conv.add_argument("--from", dest="source", default="auto", help=f"Source preset or 'auto' ({presets}).")
    p_conv.add_argument("--to", required=True, help=f"Target preset ({presets}).")
    p_conv.add_argument("--out-dir", default="outputs", help="Directory for converted .zip output.")
    p_conv.add_argument("--config", default="dumps.toml", help="Optional dumps.toml path for 3-way merges.")
    emu_choices = ", ".join(["auto", *[e.id for e in EMULATORS]])
    p_conv.add_argument(
        "--install",
        default=None,
        help=f"Auto-install converted mod into an emulator ({emu_choices}).",
    )
    p_conv.add_argument(
        "--emulator-dir",
        default=None,
        help="Optional custom base directory for portable emulator installs.",
    )
    p_conv.add_argument(
        "--install-eden",
        action="store_true",
        help="Alias for --install eden.",
    )
    p_conv.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_conv.set_defaults(func=_cmd_convert)

    p_emu = sub.add_parser("emulators", help="List supported emulators and detected install paths.")
    p_emu.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_emu.set_defaults(func=_cmd_emulators)

    p_val = sub.add_parser("validate", help="Validate a converted mod archive or folder.")
    p_val.add_argument("mod_path", help="Path to converted mod folder or archive.")
    p_val.add_argument("--to", dest="target", required=True, help=f"Expected target preset ({presets}).")
    p_val.add_argument("--config", default="dumps.toml", help="Optional dumps.toml path for TotK ZsDic.")
    p_val.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_val.set_defaults(func=_cmd_validate)

    p_merge = sub.add_parser("merge", help="Merge two or more Switch BotW mods into one unified mod .zip.")
    p_merge.add_argument("mod_paths", nargs="+", metavar="MOD_PATH", help="Two or more Switch mod folders or .zip archives (in priority order).")
    p_merge.add_argument("--to", dest="target", default="botw_switch_1.5.0", help=f"Target preset (default: botw_switch_1.5.0).")
    p_merge.add_argument("--name", default="merged_mods", help="Output merged mod name (default: merged_mods).")
    p_merge.add_argument("--out-dir", default="outputs", help="Directory for merged .zip output.")
    p_merge.add_argument("--config", default="dumps.toml", help="Optional dumps.toml path for vanilla diffing.")
    p_merge.add_argument("--install", default=None, help=f"Auto-install merged mod into an emulator ({emu_choices}).")
    p_merge.add_argument("--emulator-dir", default=None, help="Optional custom base directory for portable emulator installs.")
    p_merge.add_argument("--install-eden", action="store_true", help="Alias for --install eden.")
    p_merge.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_merge.add_argument("--with-extended-memory", action="store_true", help="Also write the experimental BotW 1.5.0 bigger-heap ExeFS patch.")
    p_merge.add_argument("--with-60fps", action="store_true", help="Also write the BotW 1.5.0 Dynamic 60 FPS ExeFS patch.")
    p_merge.set_defaults(func=_cmd_merge)

    p_cfg = sub.add_parser("init-config", help="Create a dumps.toml template.")
    p_cfg.add_argument("output", nargs="?", default="dumps.toml", help="Output path (default: dumps.toml).")
    p_cfg.add_argument("--force", action="store_true", help="Overwrite existing config file.")
    p_cfg.set_defaults(func=_cmd_init_config)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
