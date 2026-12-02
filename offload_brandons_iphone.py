"""Offloader for Brandon's iPhone

Pulls all media files from DCIM and Cloud Photo assets via pymobiledevice3 (AFC),
organizes them into YYYYMM_a date folders under D:\\iPhone_Backup\\Brandons_iPhone,
preserves timestamps, and provides live progress.
"""

import asyncio
import datetime
import os
import pathlib
import sys
import time
from typing import Any, Dict, List

from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

CHUNK_SIZE = 4 * 1024 * 1024
console = Console()

DEST_DIR = pathlib.Path(r"D:\iPhone_Backup\Brandons_iPhone")


async def collect_media(afc: AfcService) -> List[Dict[str, Any]]:
    """Scan DCIM and PhotoData/CPLAssets on the device."""
    media = []

    # 1. Scan DCIM
    try:
        dcim_folders = await afc.listdir("DCIM")
        for folder in dcim_folders:
            if folder.startswith("."):
                continue
            path = f"DCIM/{folder}"
            if await afc.isdir(path):
                files = await afc.listdir(path)
                for f in files:
                    if f.startswith("."):
                        continue
                    remote_file = f"{path}/{f}"
                    st = await afc.stat(remote_file)
                    mtime = st.get("st_mtime")
                    dt = mtime if mtime else datetime.datetime.now()
                    folder_name = dt.strftime("%Y%m_a")
                    media.append({
                        "filename": f,
                        "remote_path": remote_file,
                        "size": st.get("st_size", 0),
                        "mtime": dt.timestamp(),
                        "target_folder": folder_name,
                    })
    except Exception as e:
        console.print(f"[yellow]Warning scanning DCIM: {e}[/yellow]")

    # 2. Scan PhotoData/CPLAssets
    try:
        cpl_items = await afc.listdir("PhotoData/CPLAssets")
        for group in cpl_items:
            if group.startswith("."):
                continue
            g_path = f"PhotoData/CPLAssets/{group}"
            if await afc.isdir(g_path):
                files = await afc.listdir(g_path)
                for f in files:
                    if f.startswith("."):
                        continue
                    remote_file = f"{g_path}/{f}"
                    st = await afc.stat(remote_file)
                    mtime = st.get("st_mtime")
                    dt = mtime if mtime else datetime.datetime.now()
                    folder_name = dt.strftime("%Y%m_a")
                    media.append({
                        "filename": f,
                        "remote_path": remote_file,
                        "size": st.get("st_size", 0),
                        "mtime": dt.timestamp(),
                        "target_folder": folder_name,
                    })
    except Exception as e:
        console.print(f"[yellow]Warning scanning CPLAssets: {e}[/yellow]")

    return media


async def main():
    console.print(Panel.fit("[bold green]Offloading Brandon's iPhone[/bold green]", border_style="cyan"))
    console.print(f"Target directory: [cyan]{DEST_DIR}[/cyan]")

    DEST_DIR.mkdir(parents=True, exist_ok=True)

    async with await create_using_usbmux() as lockdown:
        async with AfcService(lockdown=lockdown) as afc:
            console.print("Scanning media on iPhone...")
            media = await collect_media(afc)

            total_files = len(media)
            total_bytes = sum(m["size"] for m in media)
            total_mb = total_bytes / (1024 * 1024)

            console.print(f"[green]Discovered {total_files} media files ({total_mb:.1f} MB)[/green]\n")

            # Check existing files
            to_download = []
            skipped = 0
            for item in media:
                dest_sub = DEST_DIR / item["target_folder"]
                dest_sub.mkdir(parents=True, exist_ok=True)
                dest_path = dest_sub / item["filename"]

                if dest_path.exists() and dest_path.stat().st_size == item["size"]:
                    skipped += 1
                else:
                    to_download.append((item, dest_path))

            if skipped > 0:
                console.print(f"[yellow]Skipping {skipped} already copied files.[/yellow]")

            console.print(f"Files to copy: [bold cyan]{len(to_download)}[/bold cyan]\n")

            if not to_download:
                console.print("[bold green]All files already downloaded![/bold green]")
                return

            progress = Progress(
                SpinnerColumn(),
                TextColumn("[bold blue]{task.description}"),
                BarColumn(bar_width=40),
                TaskProgressColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                TimeRemainingColumn(),
                TimeElapsedColumn(),
                console=console,
            )

            total_task = progress.add_task("Overall Progress", total=sum(m[0]["size"] for m in to_download))
            file_task = progress.add_task("File Progress", total=100, visible=False)

            with progress:
                for idx, (item, dest_file) in enumerate(to_download, 1):
                    progress.update(total_task, description=f"[bold blue]Copying ({idx}/{len(to_download)})")
                    progress.reset(file_task, total=item["size"], visible=True)
                    progress.update(file_task, description=f"[cyan]{item['target_folder']}/{item['filename']}")

                    part_path = dest_file.with_name(dest_file.name + ".part")
                    handle = await afc.fopen(item["remote_path"])
                    bytes_read = 0

                    with open(part_path, "wb") as out_f:
                        while bytes_read < item["size"]:
                            chunk_size = min(CHUNK_SIZE, item["size"] - bytes_read)
                            chunk = await afc.fread(handle, chunk_size)
                            if not chunk:
                                break
                            out_f.write(chunk)
                            bytes_read += len(chunk)
                            progress.update(file_task, advance=len(chunk))

                    await afc.fclose(handle)
                    part_path.replace(dest_file)

                    if item["mtime"]:
                        os.utime(dest_file, (time.time(), item["mtime"]))

                    progress.update(total_task, advance=item["size"])
                    progress.update(file_task, visible=False)

            console.print(f"\n[bold green]Success! Transferred {len(to_download)} files to {DEST_DIR}[/bold green]\n")


if __name__ == "__main__":
    asyncio.run(main())
