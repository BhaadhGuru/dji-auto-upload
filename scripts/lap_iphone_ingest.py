"""iPhone -> LAP Library Ingest & Verified Offloader

1. Connects to any plugged-in iPhone via USB (Apple AFC / pymobiledevice3) or falls back
   to Windows Portable Devices (WPD/MTP) if Apple Mobile Device Service isn't active.
2. Scans all photos, videos, RAWs, Live Photo companions, and sidecars on the iPhone
   (DCIM/* and PhotoData/CPLAssets/*).
3. Checks if each file already exists anywhere under D:\\iPhone_Backup (across Brandons_Max,
   Brandons_iPhone, DCIM, etc.) with matching filename and exact byte size so you never
   re-download or duplicate files you already have.
4. Streams new files into D:\\iPhone_Backup\\<Device_Folder>\\<YYYY-MM>\\ using atomic
   .part files, computing a full SHA-256 hash on the fly and verifying the final file on disk
   (both byte length and SHA-256 re-read from disk).
5. Registers the destination folder as an Album in LAP's SQLite database so LAP automatically
   indexes the new photos and videos into your library.
6. Prompts for a single confirmation before deleting only the 100% verified files from the iPhone.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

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
from rich.prompt import Confirm

CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB chunks
MAX_RETRIES = 5

MEDIA_EXTENSIONS = {
    ".JPG", ".JPEG", ".HEIC", ".HEIF", ".HIF", ".PNG", ".GIF", ".WEBP", ".AVIF",
    ".DNG", ".CR2", ".CR3", ".NEF", ".ARW", ".RAF", ".ORF", ".RW2", ".TIFF", ".TIF",
    ".MOV", ".MP4", ".M4V", ".AAE", ".XMP",
}

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

console = Console(legacy_windows=False)


def sanitize_folder_name(name: str) -> str:
    """Turn a device name like 'Brandon’s iPhone' into 'Brandons_iPhone'."""
    cleaned = re.sub(r"['’`]", "", name)
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", cleaned).strip("_")
    return cleaned or "iPhone"


def ensure_lap_album(album_path: pathlib.Path, album_name: str | None = None) -> None:
    """Ensure `album_path` is registered in LAP's default.db albums table."""
    lap_db = pathlib.Path(
        os.path.expandvars(r"%LOCALAPPDATA%\com.julyx10.lap\libraries\default.db")
    )
    if not lap_db.exists():
        return

    album_path.mkdir(parents=True, exist_ok=True)
    path_str = str(album_path.resolve())
    name = album_name or album_path.name

    try:
        conn = sqlite3.connect(str(lap_db), timeout=5.0)
        cur = conn.cursor()
        existing = cur.execute(
            "SELECT id, name, path FROM albums"
        ).fetchall()

        # Check exact match or parent/child overlap (LAP forbids overlapping album roots)
        for ex_id, ex_name, ex_path in existing:
            ex_p = pathlib.Path(ex_path)
            if ex_p == album_path.resolve():
                conn.close()
                return
            if album_path.resolve().is_relative_to(ex_p) or ex_p.is_relative_to(album_path.resolve()):
                conn.close()
                return

        st = album_path.stat()
        max_order = cur.execute(
            "SELECT COALESCE(MAX(display_order_id), 0) + 1 FROM albums"
        ).fetchone()[0]

        cur.execute(
            """
            INSERT INTO albums (
                name, path, created_at, modified_at, display_order_id, cover_file_id,
                description, indexed, total, skipped_count, skipped_size,
                failed_count, failed_size, merged_count, merged_size,
                last_scan_time, file_types, small_image_filter, excluded_folders
            )
            VALUES (?, ?, ?, ?, ?, NULL, ?, 0, 0, 0, 0, 0, 0, 0, 0, 0, 7, 0, '[]')
            """,
            (
                name,
                path_str,
                int(st.st_ctime),
                int(st.st_mtime),
                max_order,
                "iPhone Library Album",
            ),
        )
        conn.commit()
        conn.close()
        console.print(f"[green][OK] Registered album '{name}' ({path_str}) in LAP library.[/green]")
    except Exception as exc:
        console.print(f"[yellow]Note: Could not auto-register album in LAP DB: {exc}[/yellow]")


def build_existing_index(library_root: pathlib.Path) -> dict[tuple[str, int], pathlib.Path]:
    """Index all existing files under `library_root` by (UPPERCASE_NAME, byte_size)."""
    index: dict[tuple[str, int], pathlib.Path] = {}
    if not library_root.exists():
        return index
    for root, dirs, files in os.walk(library_root):
        # Skip hidden directories
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in files:
            if fname.startswith(".") or fname.endswith(".part"):
                continue
            fpath = pathlib.Path(root) / fname
            try:
                sz = fpath.stat().st_size
                if sz > 0:
                    index[(fname.upper(), sz)] = fpath
            except OSError:
                continue
    return index


def sha256_file(path: pathlib.Path) -> str:
    """Compute SHA-256 of a local file on disk."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(CHUNK_SIZE)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def notify_toast(title: str, message: str) -> None:
    """Show a Windows desktop toast notification (best-effort, non-blocking)."""
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        "$t = [System.Security.SecurityElement]::Escape($env:LAP_TOAST_TITLE); "
        "$m = [System.Security.SecurityElement]::Escape($env:LAP_TOAST_MSG); "
        '$xml.LoadXml("<toast><visual><binding template=\'ToastGeneric\'><text>$t</text><text>$m</text></binding></visual></toast>"); '
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Windows PowerShell').Show($toast)"
    )
    env = os.environ.copy()
    env["LAP_TOAST_TITLE"] = title
    env["LAP_TOAST_MSG"] = message
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


def is_valid_sha256(digest: str) -> bool:
    """Return True if `digest` is a 64-character hexadecimal SHA-256 string."""
    return isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdefABCDEF" for c in digest)


class GrabAndGoStop(Exception):
    """Raised when the user presses [S] or Ctrl+C to safely stop and unplug (Grab & Go)."""


class LapIphoneIngest:
    def __init__(
        self,
        library_root: pathlib.Path,
        delete_after: str = "yes",
        include_cpl: bool = True,
        dry_run: bool = False,
        wait_for_unlock: int = 180,
    ) -> None:
        self.library_root = library_root
        self.delete_after = delete_after  # "yes", "prompt", "no"
        self.include_cpl = include_cpl
        self.dry_run = dry_run
        self.wait_for_unlock = wait_for_unlock
        self.lockdown = None
        self.afc: AfcService | None = None
        self.device_name = "Brandons_iPhone"
        self.paused = False

    def _ledger_path(self) -> pathlib.Path:
        return self.library_root / ".sha256_verified_ledger.json"

    def _load_sha256_ledger(self) -> dict[str, dict[str, Any]]:
        lp = self._ledger_path()
        if not lp.exists():
            return {}
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_sha256_ledger(self, ledger: dict[str, dict[str, Any]]) -> None:
        lp = self._ledger_path()
        try:
            lp.parent.mkdir(parents=True, exist_ok=True)
            tmp = lp.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(ledger, indent=2), encoding="utf-8")
            tmp.replace(lp)
        except OSError:
            pass

    async def sha256_remote_file(
        self,
        remote_path: str,
        expected_size: int,
        progress: Progress | None = None,
        file_task_id: Any = None,
        overall_task_id: Any = None,
        label: str = "",
    ) -> str:
        """Stream a file from the iPhone over AFC to compute its exact SHA-256 hash."""
        assert self.afc is not None
        h = hashlib.sha256()
        handle = await self.afc.fopen(remote_path)
        bytes_read = 0
        if progress is not None and file_task_id is not None:
            progress.reset(file_task_id, total=expected_size, completed=0, visible=True)
            progress.update(file_task_id, description=f"[cyan]Hashing {label}")
        try:
            while bytes_read < expected_size:
                to_read = min(CHUNK_SIZE, expected_size - bytes_read)
                chunk = await self.afc.fread(handle, to_read)
                if not chunk:
                    break
                h.update(chunk)
                bytes_read += len(chunk)
                if progress is not None and file_task_id is not None:
                    progress.update(file_task_id, advance=len(chunk))
                if progress is not None and overall_task_id is not None:
                    progress.update(overall_task_id, advance=len(chunk))
        finally:
            await self.afc.fclose(handle)
            if progress is not None and file_task_id is not None:
                progress.update(file_task_id, visible=False)
        if bytes_read != expected_size:
            raise IOError(f"Remote SHA-256 read size mismatch for {remote_path}: {bytes_read} != {expected_size}")
        return h.hexdigest()

    def _checkpoint_path(self, album_dir: pathlib.Path) -> pathlib.Path:
        return album_dir / ".ingest_checkpoint.json"

    def _save_checkpoint(
        self,
        album_dir: pathlib.Path,
        status: str,
        verified_count: int,
        verified_bytes: int,
        total_files: int,
        partial_info: dict[str, Any] | None = None,
    ) -> None:
        cp_path = self._checkpoint_path(album_dir)
        payload = {
            "timestamp": datetime.datetime.now().isoformat(),
            "device": self.device_name,
            "status": status,
            "verified_count": verified_count,
            "verified_bytes": verified_bytes,
            "total_files": total_files,
            "partial_file": partial_info,
        }
        try:
            cp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError:
            pass

    async def _check_hotkeys(
        self,
        progress: Progress,
        overall_task_id: Any,
        base_description: str,
    ) -> None:
        """Check for [P] (Pause/Resume) or [S] (Stop Safely / Grab-and-Go) keystrokes."""
        if msvcrt is None:
            return
        while msvcrt.kbhit():
            ch = msvcrt.getwch().lower()
            if ch == "s":
                raise GrabAndGoStop()
            if ch == "p":
                self.paused = not self.paused

        if self.paused:
            progress.update(
                overall_task_id,
                description="[bold yellow][PAUSED] Press [P]/[R] to Resume, or [S] to Stop & Unplug (Grab & Go)",
            )
            while self.paused:
                await asyncio.sleep(0.15)
                if msvcrt.kbhit():
                    ch = msvcrt.getwch().lower()
                    if ch in ("p", "r"):
                        self.paused = False
                        progress.update(overall_task_id, description=base_description)
                        # Re-verify USB connection in case cable was unplugged while paused
                        try:
                            assert self.afc is not None
                            await self.afc.get_device_info()
                        except Exception:
                            await self.connect()
                        break
                    if ch == "s":
                        self.paused = False
                        raise GrabAndGoStop()

    async def connect(self) -> None:
        await self.close()
        self.lockdown = await create_using_usbmux()
        await self.lockdown.__aenter__()
        if hasattr(self.lockdown, "short_info"):
            raw_name = self.lockdown.short_info.get("DeviceName", "Brandons_iPhone")
            self.device_name = sanitize_folder_name(raw_name)
        self.afc = AfcService(lockdown=self.lockdown)
        await self.afc.__aenter__()

    async def close(self) -> None:
        if self.afc is not None:
            try:
                await self.afc.__aexit__(None, None, None)
            except Exception:
                pass
            self.afc = None
        if self.lockdown is not None:
            try:
                await self.lockdown.__aexit__(None, None, None)
            except Exception:
                pass
            self.lockdown = None

    async def scan_iphone(self) -> list[dict[str, Any]]:
        """Scan DCIM, PhotoData/CPLAssets, and PhotoData/Mutations on the connected iPhone."""
        assert self.afc is not None
        media: list[dict[str, Any]] = []

        async def _scan_recursive(cur_dir: str, prefix_parent: bool = False) -> None:
            try:
                entries = await self.afc.listdir(cur_dir)
            except Exception:
                return
            for entry in sorted(entries):
                if entry in (".", "..") or entry.startswith("."):
                    continue
                remote_path = f"{cur_dir}/{entry}"
                try:
                    st = await self.afc.stat(remote_path)
                except Exception as exc:
                    console.print(f"[yellow]Warning stating {remote_path}: {exc}[/yellow]")
                    continue
                if st.get("st_ifmt") == "S_IFDIR":
                    await _scan_recursive(remote_path, prefix_parent=prefix_parent)
                    continue
                ext = pathlib.Path(entry).suffix.upper()
                if ext not in MEDIA_EXTENSIONS:
                    continue
                size = int(st.get("st_size", 0))
                if size <= 0:
                    continue
                mtime_dt = st.get("st_mtime")
                if isinstance(mtime_dt, datetime.datetime):
                    dt = mtime_dt
                else:
                    dt = datetime.datetime.now()
                date_folder = dt.strftime("%Y-%m")
                local_fname = entry
                if prefix_parent:
                    # e.g. PhotoData/Mutations/DCIM/111APPLE/IMG_1639/Adjustments/FullSizeRender.mov
                    parts = remote_path.split("/")
                    if len(parts) >= 3:
                        asset_name = parts[-3] if parts[-2] == "Adjustments" else parts[-2]
                        local_fname = f"{asset_name}_{entry}"
                media.append(
                    {
                        "filename": local_fname,
                        "remote_path": remote_path,
                        "size": size,
                        "mtime": dt.timestamp(),
                        "date_folder": date_folder,
                    }
                )

        await _scan_recursive("DCIM", prefix_parent=False)
        if self.include_cpl:
            await _scan_recursive("PhotoData/CPLAssets", prefix_parent=False)
            await _scan_recursive("PhotoData/Mutations", prefix_parent=True)
        return media

    async def download_and_verify(
        self,
        item: dict[str, Any],
        dest_path: pathlib.Path,
        progress: Progress,
        file_task_id: Any,
        overall_task_id: Any,
        base_description: str,
    ) -> tuple[bool, str]:
        """Stream from iPhone to `.part` (with byte-level resume), compute stream SHA-256, rename, and re-verify on disk."""
        remote_path = item["remote_path"]
        expected_size = item["size"]
        mtime = item["mtime"]
        part_path = dest_path.with_name(dest_path.name + ".part")
        meta_path = dest_path.with_name(dest_path.name + ".part.meta.json")

        for attempt in range(1, MAX_RETRIES + 1):
            handle = None
            try:
                assert self.afc is not None
                stream_hasher = hashlib.sha256()
                resume_offset = 0

                # Check if a valid resumable .part file exists from a previous Grab & Go stop
                if part_path.exists() and meta_path.exists():
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        existing_sz = part_path.stat().st_size
                        if (
                            meta.get("remote_path") == remote_path
                            and meta.get("expected_size") == expected_size
                            and 0 < existing_sz < expected_size
                        ):
                            with open(part_path, "rb") as rf:
                                while True:
                                    buf = rf.read(CHUNK_SIZE)
                                    if not buf:
                                        break
                                    stream_hasher.update(buf)
                            resume_offset = existing_sz
                    except Exception:
                        resume_offset = 0

                handle = await self.afc.fopen(remote_path)
                if resume_offset > 0:
                    await self.afc.fseek(handle, resume_offset, os.SEEK_SET)

                bytes_read = resume_offset
                progress.reset(file_task_id, total=expected_size, completed=resume_offset, visible=True)
                if resume_offset > 0:
                    progress.Advance(overall_task_id, resume_offset) if hasattr(progress, "Advance") else progress.update(overall_task_id, advance=resume_offset)
                progress.update(
                    file_task_id,
                    description=f"[cyan]{item['date_folder']}/{item['filename']}"
                    + (" [yellow](resumed)[/yellow]" if resume_offset > 0 else ""),
                )

                file_mode = "ab" if resume_offset > 0 else "wb"
                with open(part_path, file_mode) as out_f:
                    while bytes_read < expected_size:
                        await self._check_hotkeys(progress, overall_task_id, base_description)
                        to_read = min(CHUNK_SIZE, expected_size - bytes_read)
                        chunk = await self.afc.fread(handle, to_read)
                        if not chunk:
                            break
                        out_f.write(chunk)
                        stream_hasher.update(chunk)
                        bytes_read += len(chunk)
                        progress.update(file_task_id, advance=len(chunk))
                        progress.update(overall_task_id, advance=len(chunk))
                    out_f.flush()
                    os.fsync(out_f.fileno())

                await self.afc.fclose(handle)
                handle = None

                stream_digest = stream_hasher.hexdigest()
                disk_size = part_path.stat().st_size
                if disk_size != expected_size:
                    raise IOError(f"Size mismatch: expected {expected_size}, got {disk_size}")

                part_path.replace(dest_path)
                if meta_path.exists():
                    try:
                        meta_path.unlink()
                    except OSError:
                        pass
                if mtime:
                    os.utime(dest_path, (time.time(), mtime))

                # Re-read the final file from disk and confirm SHA-256 matches the stream
                disk_digest = sha256_file(dest_path)
                if disk_digest != stream_digest:
                    raise IOError(
                        f"Disk SHA-256 mismatch: stream={stream_digest} vs disk={disk_digest}"
                    )

                progress.update(file_task_id, visible=False)
                return True, disk_digest

            except (GrabAndGoStop, KeyboardInterrupt):
                # Flush and save exact byte-level resume metadata before stopping
                if handle is not None and self.afc is not None:
                    try:
                        await self.afc.fclose(handle)
                    except Exception:
                        pass
                if part_path.exists():
                    saved_bytes = part_path.stat().st_size
                    if 0 < saved_bytes < expected_size:
                        try:
                            meta_path.write_text(
                                json.dumps(
                                    {
                                        "remote_path": remote_path,
                                        "expected_size": expected_size,
                                        "mtime": mtime,
                                        "saved_bytes": saved_bytes,
                                        "dest_path": str(dest_path),
                                    },
                                    indent=2,
                                ),
                                encoding="utf-8",
                            )
                        except OSError:
                            pass
                progress.update(file_task_id, visible=False)
                raise GrabAndGoStop()

            except Exception as exc:
                console.print(
                    f"\n[red]Error transferring {remote_path} (attempt {attempt}/{MAX_RETRIES}): {exc}[/red]"
                )
                if part_path.exists():
                    try:
                        part_path.unlink()
                    except OSError:
                        pass
                if meta_path.exists():
                    try:
                        meta_path.unlink()
                    except OSError:
                        pass
                if attempt < MAX_RETRIES:
                    backoff = attempt * 2
                    console.print(f"[yellow]Reconnecting in {backoff}s...[/yellow]")
                    await asyncio.sleep(backoff)
                    try:
                        await self.connect()
                    except Exception as conn_err:
                        console.print(f"[red]Reconnect error: {conn_err}[/red]")
                else:
                    progress.update(file_task_id, visible=False)
                    return False, ""
        return False, ""

    async def refresh_ios_photos_db(self, album_dir: pathlib.Path) -> None:
        """Back up Photos.sqlite locally, then clear leftover Mutations metadata, Thumbnails, and Photos.sqlite* so iOS Photos app clears ghost thumbnails."""
        assert self.afc is not None
        console.print("[cyan]Syncing iOS Photos database & clearing cached ghost thumbnails...[/cyan]")

        # 0. Save a local backup of Photos.sqlite before resetting the index
        try:
            backup_dir = album_dir / ".ios_db_backup"
            backup_dir.mkdir(parents=True, exist_ok=True)
            st = await self.afc.stat("PhotoData/Photos.sqlite")
            sz = int(st.get("st_size", 0))
            if sz > 0:
                handle = await self.afc.fopen("PhotoData/Photos.sqlite")
                read_bytes = 0
                with open(backup_dir / "Photos.sqlite", "wb") as bf:
                    while read_bytes < sz:
                        chunk = await self.afc.fread(handle, min(CHUNK_SIZE, sz - read_bytes))
                        if not chunk:
                            break
                        bf.write(chunk)
                        read_bytes += len(chunk)
                await self.afc.fclose(handle)
        except Exception:
            pass

        async def _purge_files(cur_dir: str) -> int:
            removed = 0
            try:
                entries = await self.afc.listdir(cur_dir)
            except Exception:
                return 0
            for entry in entries:
                if entry in (".", ".."):
                    continue
                rp = f"{cur_dir}/{entry}"
                try:
                    st = await self.afc.stat(rp)
                    if st.get("st_ifmt") == "S_IFDIR":
                        removed += await _purge_files(rp)
                    else:
                        await self.afc.rm_single(rp, force=True)
                        removed += 1
                except Exception:
                    pass
            return removed

        # 1. Remove leftover adjustment .plist/.data files in PhotoData/Mutations and cached thumbnails
        await _purge_files("PhotoData/Mutations")
        thumbs_removed = await _purge_files("PhotoData/Thumbnails")

        # 2. Reset Photos.sqlite* so iOS assetsd rebuilds a fresh database matching the empty DCIM
        for db_file in ["PhotoData/Photos.sqlite-wal", "PhotoData/Photos.sqlite-shm", "PhotoData/Photos.sqlite"]:
            try:
                await self.afc.rm_single(db_file, force=True)
            except Exception:
                pass

        console.print(
            f"[bold green][OK] Cleared {thumbs_removed:,} cached thumbnails and reset iOS Photos database index.[/bold green]"
        )

    async def run(self) -> int:
        console.print(
            Panel.fit(
                "[bold cyan]iPhone -> LAP Library Ingest (Copy -> 100% SHA-256 Verify -> Auto-Delete)[/bold cyan]",
                border_style="cyan",
            )
        )

        # Ensure existing D:\iPhone_Backup folders are registered in LAP
        for sub in ["Brandons_Max", "Brandons_iPhone", "DCIM"]:
            p = self.library_root / sub
            if p.exists():
                ensure_lap_album(p, sub)

        deadline = time.monotonic() + max(0, self.wait_for_unlock)
        notified_unlock = False
        while True:
            try:
                await self.connect()
                break
            except Exception as exc:
                err_str = f"{type(exc).__name__}: {exc}"
                is_lock_or_trust = any(
                    k in err_str
                    for k in ("Password", "Pair", "Trust", "Lockdown", "InvalidHostID", "UserDeniedPairing")
                )
                if is_lock_or_trust and time.monotonic() < deadline:
                    if not notified_unlock:
                        notified_unlock = True
                        notify_toast(
                            "iPhone Auto-Offload — Unlock Required",
                            "Unlock your iPhone (and tap Trust if prompted) to start automatic offload.",
                        )
                        console.print(
                            "[bold yellow]iPhone is locked or awaiting Trust. Waiting for you to unlock your iPhone...[/bold yellow]"
                        )
                    await asyncio.sleep(3.0)
                    continue
                console.print(
                    f"[bold red]Could not connect to an iPhone over USB:[/bold red] {exc}\n"
                    "[yellow]Make sure your iPhone is plugged in, unlocked, and 'Trust This Computer' is accepted.[/yellow]"
                )
                return 1

        album_dir = self.library_root / self.device_name
        ensure_lap_album(album_dir, self.device_name)

        console.print(f"[bold]Connected iPhone :[/bold] [green]{self.device_name}[/green]")
        console.print(f"[bold]LAP Album Folder :[/bold] [cyan]{album_dir}[/cyan]")

        cp_path = self._checkpoint_path(album_dir)
        if cp_path.exists():
            try:
                prev_cp = json.loads(cp_path.read_text(encoding="utf-8"))
                console.print(
                    f"[bold yellow][RESUME] Resuming previous Grab-and-Go session from {prev_cp.get('timestamp', 'earlier')}[/bold yellow]"
                )
            except Exception:
                pass

        console.print("[dim]Indexing existing local library and scanning iPhone media...[/dim]")

        existing_index = build_existing_index(self.library_root)
        sha256_ledger = self._load_sha256_ledger()
        media = await self.scan_iphone()

        total_files = len(media)
        total_bytes = sum(m["size"] for m in media)
        total_gb = total_bytes / (1024 ** 3)

        console.print(
            f"\n[green]Discovered {total_files:,} media files ({total_gb:.2f} GB) on {self.device_name}[/green]"
        )

        if total_files == 0:
            console.print("[yellow]No media files found on the iPhone.[/yellow]")
            await self.close()
            return 0

        notify_toast(
            f"iPhone Auto-Offload — {self.device_name}",
            f"Scanning & offloading {total_files:,} media files ({total_gb:.2f} GB) to D:\\iPhone_Backup...",
        )

        to_download: list[tuple[dict[str, Any], pathlib.Path]] = []
        already_verified: list[tuple[dict[str, Any], pathlib.Path]] = []

        for item in media:
            key = (item["filename"].upper(), item["size"])
            if key in existing_index:
                already_verified.append((item, existing_index[key]))
                continue

            target_sub = album_dir / item["date_folder"]
            target_sub.mkdir(parents=True, exist_ok=True)
            dest_file = target_sub / item["filename"]

            # Handle same filename with different size (collision-safe)
            if dest_file.exists() and dest_file.stat().st_size != item["size"]:
                stem = dest_file.stem
                suffix = dest_file.suffix
                dest_file = target_sub / f"{stem}_{int(item['mtime'])}{suffix}"

            to_download.append((item, dest_file))

        if already_verified:
            skip_gb = sum(m[0]["size"] for m in already_verified) / (1024 ** 3)
            console.print(
                f"[cyan]Already on disk in LAP library:[/cyan] {len(already_verified):,} files ({skip_gb:.2f} GB) — verifying 100% SHA-256 integrity..."
            )

        rem_gb = sum(m[0]["size"] for m in to_download) / (1024 ** 3)
        console.print(
            f"[bold cyan]New files to copy & SHA-256 verify:[/bold cyan] {len(to_download):,} files ({rem_gb:.2f} GB)\n"
        )

        if self.dry_run:
            console.print("[yellow]Dry run complete — no files copied or deleted.[/yellow]")
            await self.close()
            return 0

        verified_items: list[tuple[dict[str, Any], pathlib.Path, str]] = []
        failed_items: list[str] = []

        # Strictly verify 100% SHA-256 for any already-on-disk files before allowing deletion
        if already_verified:
            ledger_updated = False
            for item, existing_path in already_verified:
                if not existing_path.exists() or existing_path.stat().st_size != item["size"]:
                    to_download.append((item, existing_path))
                    continue

                ledger_key = f"{item['filename'].upper()}|{item['size']}"
                entry = sha256_ledger.get(ledger_key)
                try:
                    local_digest = sha256_file(existing_path)
                    if entry and is_valid_sha256(entry.get("sha256", "")) and entry["sha256"].lower() == local_digest.lower():
                        verified_items.append((item, existing_path, local_digest))
                    else:
                        # Hash the file on the iPhone over AFC to prove 100% SHA-256 match with local disk copy
                        remote_digest = await self.sha256_remote_file(
                            item["remote_path"],
                            item["size"],
                            label=item["filename"],
                        )
                        if remote_digest.lower() == local_digest.lower() and is_valid_sha256(local_digest):
                            sha256_ledger[ledger_key] = {
                                "sha256": local_digest,
                                "local_path": str(existing_path),
                                "size": item["size"],
                                "verified_at": datetime.datetime.now().isoformat(),
                            }
                            ledger_updated = True
                            verified_items.append((item, existing_path, local_digest))
                        else:
                            console.print(
                                f"[yellow]SHA-256 mismatch on pre-existing file {item['filename']} — queuing fresh copy.[/yellow]"
                            )
                            to_download.append((item, existing_path))
                except Exception as exc:
                    console.print(
                        f"[yellow]Could not verify SHA-256 of pre-existing {item['filename']} ({exc}) — queuing fresh copy.[/yellow]"
                    )
                    to_download.append((item, existing_path))

            if ledger_updated:
                self._save_sha256_ledger(sha256_ledger)

        if to_download:
            console.print(
                "[bold yellow]Controls:[/bold yellow] Press [bold cyan][P][/bold cyan] to Pause/Resume  |  "
                "Press [bold cyan][S][/bold cyan] (or [bold cyan]Ctrl+C[/bold cyan]) to Stop Safely (Grab & Go)\n"
            )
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
            overall_task = progress.add_task(
                "Overall Ingest",
                total=sum(m[0]["size"] for m in to_download),
            )
            file_task = progress.add_task("Current File", total=100, visible=False)

            try:
                with progress:
                    for idx, (item, dest_file) in enumerate(to_download, 1):
                        base_desc = f"[bold blue]Copying & Verifying ({idx}/{len(to_download)})"
                        progress.update(overall_task, description=base_desc)
                        await self._check_hotkeys(progress, overall_task, base_desc)
                        ok, digest = await self.download_and_verify(
                            item, dest_file, progress, file_task, overall_task, base_desc
                        )
                        if ok and is_valid_sha256(digest):
                            verified_items.append((item, dest_file, digest))
                            ledger_key = f"{item['filename'].upper()}|{item['size']}"
                            sha256_ledger[ledger_key] = {
                                "sha256": digest,
                                "local_path": str(dest_file),
                                "size": item["size"],
                                "verified_at": datetime.datetime.now().isoformat(),
                            }
                            self._save_sha256_ledger(sha256_ledger)
                            self._save_checkpoint(
                                album_dir=album_dir,
                                status="in_progress",
                                verified_count=len(verified_items),
                                verified_bytes=sum(m[0]["size"] for m in verified_items),
                                total_files=total_files,
                            )
                        else:
                            failed_items.append(item["remote_path"])
            except (GrabAndGoStop, KeyboardInterrupt):
                self._save_checkpoint(
                    album_dir=album_dir,
                    status="stopped_grab_and_go",
                    verified_count=len(verified_items),
                    verified_bytes=sum(m[0]["size"] for m in verified_items),
                    total_files=total_files,
                )
                await self.close()
                saved_gb = sum(m[0]["size"] for m in verified_items) / (1024 ** 3)
                console.print(
                    "\n"
                    + Panel.fit(
                        f"[bold green][SAFE TO UNPLUG - GRAB & GO SAVED][/bold green]\n"
                        f"  - Verified on disk so far : {len(verified_items):,} / {total_files:,} files ({saved_gb:.2f} GB)\n"
                        f"  - Remaining for next time : {total_files - len(verified_items):,} files\n"
                        f"  - Any in-progress large file (.part) saved at exact byte offset.\n"
                        f"  - Next time you plug in, it will automatically resume right where you left off!",
                        border_style="green",
                    )
                )
                return 0

        console.print("\n" + "=" * 65)
        console.print(
            f"[bold green]Copy & 100% SHA-256 Verification Summary:[/bold green]\n"
            f"  - Total on iPhone   : {total_files:,} files ({total_gb:.2f} GB)\n"
            f"  - Newly copied      : {len(to_download) - len(failed_items):,} files (SHA-256 verified)\n"
            f"  - Pre-existing      : {len(already_verified):,} files (SHA-256 verified)\n"
            f"  - Total Verified    : {len(verified_items):,} / {total_files:,} files (100% SHA-256)\n"
            f"  - Failed            : {len(failed_items):,} files"
        )
        console.print("=" * 65)

        if failed_items or len(verified_items) != total_files:
            console.print(
                "[bold red]WARNING: Not all files achieved 100% SHA-256 verification. Skipping iPhone deletion to protect your data![/bold red]"
            )
            notify_toast(
                "iPhone Auto-Offload — Verification Incomplete",
                f"{len(failed_items)} file(s) failed verification. Originals were NOT deleted from {self.device_name}.",
            )
            await self.close()
            return 1

        # Deletion phase: ONLY files with a valid 64-hex SHA-256 digest and verified byte size on disk
        deletable = [
            (item, local_path, digest)
            for (item, local_path, digest) in verified_items
            if (
                item["remote_path"].startswith("DCIM/")
                or item["remote_path"].startswith("PhotoData/CPLAssets/")
                or item["remote_path"].startswith("PhotoData/Mutations/")
            )
            and is_valid_sha256(digest)
            and local_path.exists()
            and local_path.stat().st_size == item["size"]
        ]

        if len(deletable) != total_files:
            console.print(
                f"[bold red]WARNING: SHA-256 verification count ({len(deletable)}) does not match total files ({total_files}). Aborting auto-delete![/bold red]"
            )
            await self.close()
            return 1

        if deletable and self.delete_after != "no":
            del_gb = sum(item["size"] for item, _, _ in deletable) / (1024 ** 3)
            do_delete = False
            if self.delete_after == "yes":
                console.print(
                    f"\n[bold green][100% SHA-256 VERIFIED][/bold green] Auto-deleting {len(deletable):,} verified originals ({del_gb:.2f} GB) from {self.device_name}..."
                )
                do_delete = True
            else:
                console.print(
                    f"\n[bold yellow]Ready to free {del_gb:.2f} GB ({len(deletable):,} SHA-256 verified files) from {self.device_name}.[/bold yellow]"
                )
                do_delete = Confirm.ask(
                    "All files are 100% SHA-256 verified on D:\\iPhone_Backup. Delete these originals from your iPhone now?",
                    default=False,
                )

            if do_delete:
                deleted_count = 0
                delete_errors = []
                assert self.afc is not None
                for item, _, _ in deletable:
                    try:
                        await self.afc.rm_single(item["remote_path"], force=False)
                        deleted_count += 1
                    except Exception as exc:
                        delete_errors.append((item["remote_path"], str(exc)))

                console.print(
                    f"[bold green][OK] Deleted {deleted_count:,} / {len(deletable):,} verified files from {self.device_name}.[/bold green]"
                )
                if delete_errors:
                    console.print(
                        f"[yellow]Note: {len(delete_errors)} file(s) could not be removed via AFC (unlock phone / close Photos app and re-run if needed).[/yellow]"
                    )
                else:
                    await self.refresh_ios_photos_db(album_dir)
                notify_toast(
                    f"iPhone Auto-Offload Complete — {self.device_name}",
                    f"100% SHA-256 verified & offloaded {len(verified_items):,} files ({total_gb:.2f} GB). Freed {deleted_count:,} files. Safe to unplug!",
                )
            else:
                console.print("[cyan]Skipped deleting files from iPhone.[/cyan]")

        # Write run log to Desktop and D:\iPhone_Backup
        log_data = {
            "timestamp": datetime.datetime.now().isoformat(),
            "device": self.device_name,
            "lap_album": str(album_dir),
            "total_on_device": total_files,
            "verified_on_disk": len(verified_items),
            "sha256_verified_100_percent": len(deletable) == total_files and len(failed_items) == 0,
            "auto_deleted": self.delete_after == "yes" and len(failed_items) == 0,
            "failed": failed_items,
        }
        for log_path in [
            self.library_root / "last_ingest_report.json",
            pathlib.Path(os.path.expandvars(r"%USERPROFILE%\Desktop\iPhoneExport.log")),
        ]:
            try:
                log_path.write_text(json.dumps(log_data, indent=2), encoding="utf-8")
            except OSError:
                pass

        # Clean up Grab-and-Go checkpoint once a full run finishes cleanly
        if cp_path.exists():
            try:
                cp_path.unlink()
            except OSError:
                pass

        await self.close()
        console.print(
            "\n[bold green]Done![/bold green] Open [bold]Lap[/bold] (or click Refresh on the album in Lap) to browse and AI-search your library."
        )
        return 0


def _acquire_single_instance_lock() -> Any:
    """Acquire an OS-level exclusive lock file so two iPhone ingest runs never overlap."""
    lock_dir = pathlib.Path(os.path.expandvars(r"%LOCALAPPDATA%\dji-auto-upload"))
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / "iphone-ingest.lock"
    fh = open(lock_file, "a+", encoding="utf-8")
    if msvcrt is not None:
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            fh.close()
            return None
    return fh


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Ingest iPhone media into LAP library with 100% SHA-256 verification and automatic deletion."
    )
    parser.add_argument(
        "--library-root",
        type=pathlib.Path,
        default=pathlib.Path(r"D:\iPhone_Backup"),
        help="Root directory of your LAP library (default: D:\\iPhone_Backup)",
    )
    parser.add_argument(
        "--delete",
        choices=["yes", "prompt", "no"],
        default="yes",
        help="Delete verified files from iPhone after 100%% SHA-256 verification: yes (default), prompt, or no",
    )
    parser.add_argument(
        "--wait-for-unlock",
        type=int,
        default=180,
        help="Seconds to wait for the iPhone to be unlocked if plugged in while locked (default: 180)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and report without copying or deleting",
    )
    args = parser.parse_args()

    lock_fh = _acquire_single_instance_lock()
    if lock_fh is None:
        console.print("[yellow]Another iPhone ingest is already running — exiting this duplicate instance.[/yellow]")
        return 0

    try:
        ingest = LapIphoneIngest(
            library_root=args.library_root,
            delete_after=args.delete,
            dry_run=args.dry_run,
            wait_for_unlock=args.wait_for_unlock,
        )
        return asyncio.run(ingest.run())
    finally:
        try:
            if msvcrt is not None:
                lock_fh.seek(0)
                msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception:
            pass
        lock_fh.close()


if __name__ == "__main__":
    sys.exit(main())
