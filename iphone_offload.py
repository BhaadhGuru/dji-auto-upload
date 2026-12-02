"""iPhone Media Offloader

Robustly pulls DCIM media from a connected iOS device using pymobiledevice3 (AFC).
Supports resume (skipping existing files with matching sizes), atomic writes via .part
files, timestamp preservation, automatic reconnects, and Rich progress bars.
"""

import argparse
import asyncio
import json
import os
import pathlib
import sys
import time
from datetime import datetime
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

CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB chunk size for high throughput
MAX_RETRIES = 5

console = Console()


class iPhoneOffloader:
    def __init__(self, dest_dir: pathlib.Path, dry_run: bool = False):
        self.dest_dir = dest_dir
        self.dry_run = dry_run
        self.lockdown = None
        self.afc = None

    async def connect(self):
        """Establish or re-establish connection to iOS AFC."""
        if self.afc:
            try:
                await self.afc.close()
            except Exception:
                pass
        if self.lockdown:
            try:
                await self.lockdown.close()
            except Exception:
                pass

        self.lockdown = await create_using_usbmux()
        self.afc = AfcService(lockdown=self.lockdown)

    async def close(self):
        """Cleanly close connection."""
        if self.afc:
            try:
                await self.afc.close()
            except Exception:
                pass
        if self.lockdown:
            try:
                await self.lockdown.close()
            except Exception:
                pass

    async def scan_media(self) -> List[Dict[str, Any]]:
        """Scan all DCIM folders on the device and collect metadata."""
        items = await self.afc.listdir("DCIM")
        media_files = []

        folder_list = [f for f in items if not f.startswith(".")]
        folder_list.sort()

        for folder in folder_list:
            remote_folder = f"DCIM/{folder}"
            if await self.afc.isdir(remote_folder):
                files = await self.afc.listdir(remote_folder)
                valid_files = [f for f in files if not f.startswith(".")]
                valid_files.sort()

                for f in valid_files:
                    remote_path = f"{remote_folder}/{f}"
                    try:
                        st = await self.afc.stat(remote_path)
                        media_files.append({
                            "folder": folder,
                            "filename": f,
                            "remote_path": remote_path,
                            "size": st.get("st_size", 0),
                            "mtime": st.get("st_mtime").timestamp() if st.get("st_mtime") else None,
                        })
                    except Exception as e:
                        console.print(f"[yellow]Warning: Could not stat {remote_path}: {e}[/yellow]")

        return media_files

    async def download_file_with_retry(
        self,
        file_info: Dict[str, Any],
        dest_path: pathlib.Path,
        progress: Progress,
        file_task_id: Any,
    ) -> bool:
        """Download a single file using chunked streaming with retries."""
        remote_path = file_info["remote_path"]
        expected_size = file_info["size"]
        mtime = file_info["mtime"]
        part_path = dest_path.with_name(dest_path.name + ".part")

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                handle = await self.afc.fopen(remote_path)
                bytes_read = 0

                progress.reset(file_task_id, total=expected_size, visible=True)
                progress.update(file_task_id, description=f"[cyan]Copying {file_info['filename']}")

                with open(part_path, "wb") as out_f:
                    while bytes_read < expected_size:
                        to_read = min(CHUNK_SIZE, expected_size - bytes_read)
                        chunk = await self.afc.fread(handle, to_read)
                        if not chunk:
                            break
                        out_f.write(chunk)
                        bytes_read += len(chunk)
                        progress.update(file_task_id, advance=len(chunk))

                await self.afc.fclose(handle)

                # Verify downloaded size
                actual_size = part_path.stat().st_size
                if actual_size != expected_size:
                    raise IOError(f"Size mismatch: expected {expected_size}, got {actual_size}")

                # Atomic rename
                part_path.replace(dest_path)

                # Preserve timestamp
                if mtime:
                    os.utime(dest_path, (time.time(), mtime))

                progress.update(file_task_id, visible=False)
                return True

            except Exception as e:
                console.print(f"\n[red]Error on {remote_path} (attempt {attempt}/{MAX_RETRIES}): {e}[/red]")
                if part_path.exists():
                    try:
                        part_path.unlink()
                    except Exception:
                        pass

                if attempt < MAX_RETRIES:
                    backoff = attempt * 2
                    console.print(f"[yellow]Reconnecting to iPhone in {backoff}s...[/yellow]")
                    await asyncio.sleep(backoff)
                    try:
                        await self.connect()
                    except Exception as re_err:
                        console.print(f"[red]Reconnect failed: {re_err}[/red]")
                else:
                    progress.update(file_task_id, visible=False)
                    return False

        return False

    async def run(self):
        console.print(Panel.fit("[bold green]iPhone Media Offloader[/bold green]\nConnecting to device...", border_style="cyan"))
        await self.connect()

        dev_name = "Connected iPhone"
        if self.lockdown and hasattr(self.lockdown, "short_info"):
            dev_name = self.lockdown.short_info.get("DeviceName", dev_name)

        console.print(f"[bold]Device:[/bold] {dev_name}")
        console.print(f"[bold]Destination:[/bold] {self.dest_dir}")
        console.print("[dim]Scanning media library (DCIM)...[/dim]")

        files = await self.scan_media()
        total_files = len(files)
        total_bytes = sum(f["size"] for f in files)
        total_gb = total_bytes / (1024**3)

        console.print(f"\n[green]Found {total_files:,} media files ({total_gb:.2f} GB)[/green]\n")

        if self.dry_run:
            console.print("[yellow]Dry run specified. Exiting without copying files.[/yellow]")
            await self.close()
            return

        # Prepare directory structure
        self.dest_dir.mkdir(parents=True, exist_ok=True)

        # Plan transfers: check what already exists
        to_download = []
        already_transferred = 0
        already_transferred_bytes = 0

        for f in files:
            target_folder = self.dest_dir / "DCIM" / f["folder"]
            target_folder.mkdir(parents=True, exist_ok=True)
            dest_file = target_folder / f["filename"]

            if dest_file.exists() and dest_file.stat().st_size == f["size"]:
                already_transferred += 1
                already_transferred_bytes += f["size"]
            else:
                to_download.append((f, dest_file))

        if already_transferred > 0:
            console.print(
                f"[cyan]Resume check:[/cyan] {already_transferred:,} files "
                f"({already_transferred_bytes / (1024**3):.2f} GB) already exist and will be skipped."
            )
            console.print(
                f"[bold cyan]Remaining to copy:[/bold cyan] {len(to_download):,} files "
                f"({(total_bytes - already_transferred_bytes) / (1024**3):.2f} GB)\n"
            )

        if not to_download:
            console.print("[bold green]All media files have already been offloaded! Everything is up to date.[/bold green]")
            await self.close()
            return

        # Setup Progress display
        overall_progress = Progress(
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

        overall_task = overall_progress.add_task(
            "Overall Progress",
            total=total_bytes,
            completed=already_transferred_bytes,
        )

        file_progress_task = overall_progress.add_task(
            "Current File",
            total=100,
            visible=False,
        )

        successful_transfers = 0
        failed_files = []
        start_time = time.time()

        with overall_progress:
            for idx, (file_info, dest_file) in enumerate(to_download, 1):
                overall_progress.update(
                    overall_task,
                    description=f"[bold blue]Offloading ({idx}/{len(to_download)})",
                )

                success = await self.download_file_with_retry(
                    file_info,
                    dest_file,
                    overall_progress,
                    file_progress_task,
                )

                if success:
                    successful_transfers += 1
                    overall_progress.update(overall_task, advance=file_info["size"])
                else:
                    failed_files.append(file_info["remote_path"])

        await self.close()
        elapsed = time.time() - start_time

        # Save summary report
        summary = {
            "device": dev_name,
            "destination": str(self.dest_dir),
            "timestamp": datetime.now().isoformat(),
            "total_files_on_device": total_files,
            "total_size_bytes": total_bytes,
            "previously_completed": already_transferred,
            "newly_downloaded": successful_transfers,
            "failed_count": len(failed_files),
            "failed_files": failed_files,
            "elapsed_seconds": round(elapsed, 1),
        }

        summary_path = self.dest_dir / "transfer_summary.json"
        with open(summary_path, "w", encoding="utf-8") as sf:
            json.dump(summary, sf, indent=2)

        console.print("\n" + "=" * 60)
        console.print(f"[bold green]Transfer Complete![/bold green]")
        console.print(f"Total time elapsed: {elapsed / 60:.1f} minutes")
        console.print(f"Newly transferred: {successful_transfers:,} files")
        console.print(f"Previously existing (skipped): {already_transferred:,} files")
        if failed_files:
            console.print(f"[bold red]Failed files ({len(failed_files)}):[/bold red] See {summary_path}")
        else:
            console.print("[green]0 errors recorded.[/green]")
        console.print(f"Summary log saved to: [underline]{summary_path}[/underline]")
        console.print("=" * 60 + "\n")


def parse_args():
    parser = argparse.ArgumentParser(description="Offload DCIM media from iPhone to external storage.")
    parser.add_argument(
        "--dest",
        type=pathlib.Path,
        default=pathlib.Path("D:/iPhone_Backup"),
        help="Destination directory (default: D:/iPhone_Backup)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and calculate size without downloading",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    offloader = iPhoneOffloader(dest_dir=args.dest, dry_run=args.dry_run)
    try:
        asyncio.run(offloader.run())
    except KeyboardInterrupt:
        console.print("\n[yellow]Transfer interrupted by user. Run again to resume where you left off.[/yellow]")
        sys.exit(0)
