"""Safe mod unpacking and staging utilities."""

from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True)
class StagedMod:
    """Represents a mod unpacked into a staging directory."""

    root: Path
    package_kind: str
    cleanup_dir: Path | None = None

    def cleanup(self) -> None:
        """Remove temporary extracted files if owned by staging."""
        if self.cleanup_dir and self.cleanup_dir.exists():
            shutil.rmtree(self.cleanup_dir, ignore_errors=True)


def _safe_extract_zip(archive_path: Path, dest_dir: Path) -> None:
    """Extract a zip-compatible archive while blocking path traversal."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            target = (dest_resolved / member.filename).resolve()
            if not target.is_relative_to(dest_resolved):
                raise ValueError(f"Unsafe archive entry path: {member.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)


def _extract_with_external(archive_path: Path, dest_dir: Path) -> bool:
    """Try extracting .7z/.rar/other archives via 7z, 7za, or bsdtar."""
    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)  # Avoid Steam overlay interference
    for tool in ("7z", "7za"):
        exe = shutil.which(tool)
        if exe:
            proc = subprocess.run(
                [exe, "x", "-y", f"-o{dest_dir}", str(archive_path)],
                env=env,
                capture_output=True,
                text=True,
            )
            if proc.returncode == 0:
                return True
    bsdtar = shutil.which("bsdtar")
    if bsdtar:
        proc = subprocess.run(
            [bsdtar, "-xf", str(archive_path), "-C", str(dest_dir)],
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            return True
    return False


def unwrap_nested_archive(staged: StagedMod) -> Path | None:
    """If an extracted archive only contains a single inner mod archive (.bnp/.zip/.7z), return it."""
    files = [p for p in staged.root.rglob("*") if p.is_file() and not p.name.startswith(".")]
    mod_archives = [p for p in files if p.suffix.lower() in {".bnp", ".zip", ".7z", ".tkcl"}]
    non_doc_files = [
        p for p in files if p.suffix.lower() not in {".txt", ".md", ".url", ".png", ".jpg", ".jpeg"}
    ]
    if len(mod_archives) == 1 and len(non_doc_files) == 1:
        return mod_archives[0]
    return None


def stage_mod(source: Path, staging_parent: Path) -> StagedMod:
    """Stage a mod directory or archive (.zip/.bnp/.7z/.rar/.tar/.tkcl) for inspection."""
    if not source.exists():
        raise FileNotFoundError(f"Mod path does not exist: {source}")

    if source.is_dir():
        return StagedMod(root=source, package_kind="directory", cleanup_dir=None)

    suffix = source.suffix.lower()
    staging_parent.mkdir(parents=True, exist_ok=True)
    extract_dir = staging_parent / f"staged_{source.stem}"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True)

    if zipfile.is_zipfile(source):
        kind = "bnp" if suffix == ".bnp" else "tkcl" if suffix == ".tkcl" else "zip"
        _safe_extract_zip(source, extract_dir)
        return StagedMod(root=extract_dir, package_kind=kind, cleanup_dir=extract_dir)

    if tarfile.is_tarfile(source):
        with tarfile.open(source, "r:*") as tf:
            tf.extractall(extract_dir, filter="data")
        return StagedMod(root=extract_dir, package_kind="tar", cleanup_dir=extract_dir)

    if _extract_with_external(source, extract_dir):
        kind = suffix.lstrip(".") or "archive"
        return StagedMod(root=extract_dir, package_kind=kind, cleanup_dir=extract_dir)

    shutil.rmtree(extract_dir, ignore_errors=True)
    raise ValueError(
        f"Unsupported mod input '{source.name}'. Expected a folder, .zip, .bnp, .tkcl, .7z, .rar, or .tar archive."
    )
