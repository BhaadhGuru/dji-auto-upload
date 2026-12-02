"""Windows Explorer Right-Click Handler: Add Folder or File to LAP Library / Album.

Usage:
  # Add a folder as a LAP Album (or copy into D:\\iPhone_Backup\\Imported):
  pythonw.exe lap_context_menu.py add-album "<path>"

  # Import a file or folder into your LAP Library (D:\\iPhone_Backup\\Imported\\<YYYY-MM>\\):
  pythonw.exe lap_context_menu.py import-to-library "<path>"

  # Install / remove Windows Explorer right-click menu entries (HKCU, no admin needed):
  python.exe lap_context_menu.py install
  python.exe lap_context_menu.py uninstall
"""

from __future__ import annotations

import argparse
import datetime
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import winreg

LAP_EXE = pathlib.Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Lap\Lap.exe"))
LAP_DB = pathlib.Path(
    os.path.expandvars(r"%LOCALAPPDATA%\com.julyx10.lap\libraries\default.db")
)
DEFAULT_IMPORT_ALBUM_DIR = pathlib.Path(r"D:\iPhone_Backup\Imported")


def notify_toast(title: str, message: str) -> None:
    """Show a Windows toast notification using PowerShell."""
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
            timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except Exception:
        pass


def register_album_in_db(folder_path: pathlib.Path, album_name: str | None = None) -> tuple[bool, str]:
    """Register `folder_path` in LAP's default.db albums table."""
    folder_path = folder_path.resolve()
    folder_path.mkdir(parents=True, exist_ok=True)
    name = album_name or folder_path.name

    if not LAP_DB.exists():
        return False, f"LAP database not found at {LAP_DB}. Open Lap once first."

    conn = sqlite3.connect(str(LAP_DB), timeout=10.0)
    cur = conn.cursor()
    existing = cur.execute("SELECT id, name, path FROM albums").fetchall()

    for ex_id, ex_name, ex_path in existing:
        ex_p = pathlib.Path(ex_path).resolve()
        if ex_p == folder_path:
            conn.close()
            return True, f"'{ex_name}' is already in your LAP Albums."
        if folder_path.is_relative_to(ex_p):
            conn.close()
            return True, f"Already inside LAP Album '{ex_name}' ({ex_p})."
        if ex_p.is_relative_to(folder_path):
            conn.close()
            return (
                False,
                f"Cannot add '{folder_path}' because it contains existing album '{ex_name}' ({ex_p}).",
            )

    st = folder_path.stat()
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
            str(folder_path),
            int(st.st_ctime),
            int(st.st_mtime),
            max_order,
            "Added from Windows Explorer",
        ),
    )
    conn.commit()
    conn.close()
    return True, f"Added '{name}' ({folder_path}) to LAP Albums."


def restart_or_launch_lap(new_album_added: bool = False) -> None:
    """Launch LAP if not running, or restart it when a brand-new root album was added so Tauri's directory scope picks it up."""
    if not LAP_EXE.exists():
        return
    try:
        res = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Lap.exe", "/NH"],
            capture_output=True,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        is_running = "Lap.exe" in res.stdout
        if is_running and new_album_added:
            subprocess.run(
                ["taskkill", "/IM", "Lap.exe"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            subprocess.Popen([str(LAP_EXE)], close_fds=True)
        elif not is_running:
            subprocess.Popen([str(LAP_EXE)], close_fds=True)
    except Exception:
        pass


def action_add_album(target: pathlib.Path) -> int:
    """Add `target` (or its parent folder if a file was clicked) as a LAP Album."""
    folder = target if target.is_dir() else target.parent
    ok, msg = register_album_in_db(folder)
    notify_toast("LAP Photo Manager", msg)
    if ok:
        restart_or_launch_lap(new_album_added="Added '" in msg)
    return 0 if ok else 1


def copy_into_library(src_file: pathlib.Path, album_root: pathlib.Path) -> pathlib.Path:
    """Copy a single file into `album_root/<YYYY-MM>/` preserving timestamps and avoiding collisions."""
    st = src_file.stat()
    dt = datetime.datetime.fromtimestamp(st.st_mtime)
    dest_dir = album_root / dt.strftime("%Y-%m")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_file = dest_dir / src_file.name

    if dest_file.exists():
        if dest_file.stat().st_size == st.st_size:
            return dest_file
        dest_file = dest_dir / f"{src_file.stem}_{int(st.st_mtime)}{src_file.suffix}"

    shutil.copy2(src_file, dest_file)
    return dest_file


def action_import_to_library(target: pathlib.Path) -> int:
    """Copy a file or folder's media into D:\\iPhone_Backup\\Imported\\<YYYY-MM>\\ and ensure the album is in LAP."""
    ok, reg_msg = register_album_in_db(DEFAULT_IMPORT_ALBUM_DIR, "Imported")
    new_album = "Added '" in reg_msg

    count = 0
    if target.is_file():
        copy_into_library(target, DEFAULT_IMPORT_ALBUM_DIR)
        count = 1
    elif target.is_dir():
        for root, dirs, files in os.walk(target):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                if f.startswith("."):
                    continue
                fp = pathlib.Path(root) / f
                copy_into_library(fp, DEFAULT_IMPORT_ALBUM_DIR)
                count += 1

    notify_toast(
        "LAP Photo Manager — Imported",
        f"Imported {count} file(s) from '{target.name}' into {DEFAULT_IMPORT_ALBUM_DIR}.",
    )
    restart_or_launch_lap(new_album_added=new_album)
    return 0


def install_context_menu() -> int:
    """Register right-click context menu entries under HKCU\\Software\\Classes."""
    script_path = str(pathlib.Path(__file__).resolve())
    pythonw = pathlib.Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = pathlib.Path(sys.executable)
    icon_path = str(LAP_EXE) if LAP_EXE.exists() else str(pythonw)

    entries = [
        # Right-click on any Folder -> Add Folder as LAP Album
        (
            r"Software\Classes\Directory\shell\LAP_AddAlbum",
            "Add Folder as LAP Album",
            f'"{pythonw}" "{script_path}" add-album "%1"',
        ),
        # Right-click on any Folder -> Import Folder into LAP Library
        (
            r"Software\Classes\Directory\shell\LAP_ImportFolder",
            "Import Folder into LAP Library",
            f'"{pythonw}" "{script_path}" import-to-library "%1"',
        ),
        # Right-click inside a Folder background -> Add This Folder as LAP Album
        (
            r"Software\Classes\Directory\Background\shell\LAP_AddAlbum",
            "Add Folder as LAP Album",
            f'"{pythonw}" "{script_path}" add-album "%V"',
        ),
        # Right-click on any File -> Import File into LAP Library
        (
            r"Software\Classes\*\shell\LAP_ImportFile",
            "Import into LAP Library",
            f'"{pythonw}" "{script_path}" import-to-library "%1"',
        ),
        # Right-click on any File -> Add Containing Folder as LAP Album
        (
            r"Software\Classes\*\shell\LAP_AddParentAlbum",
            "Add Containing Folder as LAP Album",
            f'"{pythonw}" "{script_path}" add-album "%1"',
        ),
    ]

    for reg_path, label, command in entries:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, label)
            winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, icon_path)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"{reg_path}\\command") as cmd_key:
            winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, command)

    print("Installed LAP Windows Explorer context menu entries.")
    return 0


def uninstall_context_menu() -> int:
    """Remove the LAP right-click context menu entries from HKCU."""
    keys = [
        r"Software\Classes\Directory\shell\LAP_AddAlbum",
        r"Software\Classes\Directory\shell\LAP_ImportFolder",
        r"Software\Classes\Directory\Background\shell\LAP_AddAlbum",
        r"Software\Classes\*\shell\LAP_ImportFile",
        r"Software\Classes\*\shell\LAP_AddParentAlbum",
    ]
    for reg_path in keys:
        for sub in [f"{reg_path}\\command", reg_path]:
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
            except OSError:
                pass
    print("Removed LAP Windows Explorer context menu entries.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="LAP Windows Explorer Right-Click Context Menu handler.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("install", help="Install Windows Explorer right-click menu items")
    sub.add_parser("uninstall", help="Remove Windows Explorer right-click menu items")

    p_add = sub.add_parser("add-album", help="Add a folder (or file's parent folder) as a LAP Album")
    p_add.add_argument("path", type=pathlib.Path)

    p_imp = sub.add_parser("import-to-library", help="Import a file or folder into D:\\iPhone_Backup\\Imported")
    p_imp.add_argument("path", type=pathlib.Path)

    args = parser.parse_args()
    if args.cmd == "install":
        return install_context_menu()
    if args.cmd == "uninstall":
        return uninstall_context_menu()
    if args.cmd == "add-album":
        return action_add_album(args.path)
    if args.cmd == "import-to-library":
        return action_import_to_library(args.path)
    return 1


if __name__ == "__main__":
    sys.exit(main())
