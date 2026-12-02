#!/usr/bin/env python3
"""
Safe Clip Renamer for dji-auto-upload
====================================
Renames a video/photo in your staging folder (e.g. D:\\DJI_UPLOAD\\2026-11-08)
while keeping:
  1. Associated sidecars (.SRT, .AIS, .LRF, .JPG) in sync with the new name.
  2. The .uploaded ledger updated so rclone will NOT re-upload duplicates to cloud.

Usage:
    python rename_clip.py <path-to-file> <new-name-or-suffix>

Examples:
    # Append shot type to filename:
    python rename_clip.py "D:\\DJI_UPLOAD\\2026-11-08\\DJI_20261108090642_0016_D.MP4" --add "Quickshot_Circle"
    # Result: DJI_20261108090642_0016_D_Quickshot_Circle.MP4 (and .SRT)

    # Replace filename entirely:
    python rename_clip.py "D:\\DJI_UPLOAD\\2026-11-08\\DJI_0016.MP4" "DJI_0016_Dronie.MP4"
"""

import argparse
import sys
from pathlib import Path


def update_ledger(stage_dir: Path, old_name: str, new_name: str, size: int) -> None:
    ledger_file = stage_dir / ".uploaded"
    if not ledger_file.is_file():
        return

    lines = ledger_file.read_text(encoding="utf-8").splitlines()
    new_lines = []
    found = False

    for line in lines:
        parts = line.split("\t")
        if parts[0] == old_name:
            new_lines.append(f"{new_name}\t{size}")
            found = True
        else:
            new_lines.append(line)

    if not found:
        new_lines.append(f"{new_name}\t{size}")

    ledger_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    print(f"  [Ledger] Updated entry in {ledger_file.name}: {old_name} -> {new_name}")


def rename_clip(file_path: Path, new_name: str | None = None, add_suffix: str | None = None) -> None:
    if not file_path.exists():
        print(f"Error: File '{file_path}' not found.", file=sys.stderr)
        sys.exit(1)

    parent = file_path.parent
    old_stem = file_path.stem
    ext = file_path.suffix

    if add_suffix:
        clean_suffix = add_suffix.strip("_")
        target_stem = f"{old_stem}_{clean_suffix}"
        target_name = f"{target_stem}{ext}"
    elif new_name:
        target_p = Path(new_name)
        target_stem = target_p.stem
        target_name = target_p.name if target_p.suffix else f"{target_p.name}{ext}"
    else:
        print("Error: Specify either a new name or --add suffix.", file=sys.stderr)
        sys.exit(1)

    dest_file = parent / target_name
    if dest_file.exists() and dest_file != file_path:
        print(f"Error: Target '{dest_file.name}' already exists.", file=sys.stderr)
        sys.exit(1)

    # 1. Collect all companion sidecars (.SRT, .AIS, .LRF, etc.)
    sidecars = []
    for sibling in parent.iterdir():
        if sibling.is_file() and sibling.stem == old_stem and sibling != file_path:
            sidecars.append(sibling)

    file_size = file_path.stat().st_size

    # 2. Rename primary media file
    file_path.rename(dest_file)
    print(f"[OK] Renamed: {file_path.name} -> {dest_file.name}")
    update_ledger(parent, file_path.name, dest_file.name, file_size)

    # 3. Rename any sidecars (.SRT, .AIS, etc.)
    for sc in sidecars:
        sc_dest = parent / f"{target_stem}{sc.suffix}"
        sc_size = sc.stat().st_size
        sc.rename(sc_dest)
        print(f"  [Sidecar] Renamed: {sc.name} -> {sc_dest.name}")
        update_ledger(parent, sc.name, sc_dest.name, sc_size)


def main():
    parser = argparse.ArgumentParser(description="Safely rename drone/camera footage in staging folders.")
    parser.add_argument("file", type=Path, help="Path to the file to rename")
    parser.add_argument("new_name", nargs="?", default=None, help="New full filename")
    parser.add_argument("--add", "-a", dest="suffix", default=None, help="Append a shot label (e.g. Quickshot_Circle)")

    args = parser.parse_args()
    rename_clip(args.file, new_name=args.new_name, add_suffix=args.suffix)


if __name__ == "__main__":
    main()

