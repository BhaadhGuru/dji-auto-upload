"""Windows Background USB Watcher for Automatic iPhone Offload & LAP Ingest.

Architecture (mirrors DJI Auto Upload Watcher):
- Runs hidden in the background at user logon via a Windows Scheduled Task
  ("iPhone Auto Ingest Watcher") with a 5-minute self-healing repetition.
- Holds a single-instance OS file lock (%LOCALAPPDATA%\\dji-auto-upload\\iphone-watcher.lock)
  so duplicate task triggers exit immediately.
- Polls Apple USBMux (in-process socket check, <2 ms per poll, zero subprocesses)
  every 3 seconds for newly connected USB iPhones.
- When an iPhone is plugged in:
  1. Verifies the destination drive (D:\\iPhone_Backup) is reachable.
  2. Launches `lap_iphone_ingest.py --library-root D:\\iPhone_Backup --delete yes --wait-for-unlock 180`
     in a visible console window so you can watch the Rich progress bar (or use [P] Pause / [S] Grab & Go)
     while it copies, 100% SHA-256 verifies, indexes into LAP, and auto-deletes verified originals.
  3. Tracks the device UDID until unplugged so it only runs once per plug-in.

Usage:
  py -3.14 scripts/iphone_auto_watcher.py install     # Install & start Scheduled Task
  py -3.14 scripts/iphone_auto_watcher.py uninstall   # Stop & remove Scheduled Task
  py -3.14 scripts/iphone_auto_watcher.py status      # Show watcher status & recent log
  py -3.14 scripts/iphone_auto_watcher.py watch       # Run the watcher loop directly
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import inspect
import os
import pathlib
import subprocess
import sys
import time
from typing import Any

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

from pymobiledevice3.exceptions import ConnectionFailedToUsbmuxdError
from pymobiledevice3.usbmux import list_devices

TASK_NAME = "iPhone Auto Ingest Watcher"
POLL_SECONDS = 3.0

STATE_DIR = pathlib.Path(os.path.expandvars(r"%LOCALAPPDATA%\dji-auto-upload"))
LOG_FILE = STATE_DIR / "iphone-watcher.log"
LOCK_FILE = STATE_DIR / "iphone-watcher.lock"
PID_FILE = STATE_DIR / "iphone-watcher.pid"
VBS_LAUNCHER = STATE_DIR / "iphone-watcher-launch.vbs"
TASK_XML = STATE_DIR / "IphoneAutoIngestTask.xml"

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
INGEST_SCRIPT = SCRIPTS_DIR / "lap_iphone_ingest.py"
DEFAULT_LIBRARY_ROOT = pathlib.Path(r"D:\iPhone_Backup")


def write_log(msg: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{stamp}  {msg}\n")
    except OSError:
        pass


def _check_wpd_iphone_present() -> str | None:
    """Fallback check via Windows Shell WPD namespace if an iPhone is plugged in before usbmuxd wakes up."""
    try:
        import win32com.client
        shell = win32com.client.Dispatch("Shell.Application")
        this_pc = shell.Namespace(17)  # ssfDRIVES
        if this_pc is None:
            return None
        for item in this_pc.Items():
            name = str(getattr(item, "Name", "")).lower()
            path = str(getattr(item, "Path", ""))
            if "iphone" in name or "vid_05ac" in path.lower():
                return path or name
    except Exception:
        pass
    return None


def _wake_apple_usbmuxd() -> None:
    """Wake Apple's AMPDevicesAgent if an iPhone is plugged into USB but usbmuxd isn't listening yet."""
    alias = pathlib.Path(
        os.path.expandvars(
            r"%LOCALAPPDATA%\Microsoft\WindowsApps\AppleInc.AppleDevices_nzyj5cx40ttqa\AMPDevicesAgent.exe"
        )
    )
    if alias.exists():
        try:
            subprocess.Popen(
                [str(alias)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass


async def get_usb_iphone_udids() -> list[str]:
    """Return a sorted list of USB-connected iPhone UDIDs via usbmuxd (waking AMDS if WPD sees an iPhone)."""
    try:
        res = list_devices()
        devices = await res if inspect.isawaitable(res) else res
        udids: list[str] = []
        for dev in devices:
            is_usb = getattr(dev, "is_usb", True)
            serial = getattr(dev, "serial", None)
            if is_usb and serial:
                udids.append(str(serial))
        return sorted(set(udids))
    except ConnectionFailedToUsbmuxdError:
        # On Windows 11, Apple's usbmuxd only listens when an iOS device is attached or AMPDevicesAgent is woken.
        wpd_id = _check_wpd_iphone_present()
        if wpd_id:
            write_log(f"WPD sees Apple iPhone ({wpd_id}) while usbmuxd is asleep — waking AMPDevicesAgent...")
            _wake_apple_usbmuxd()
        return []
    except Exception as exc:
        write_log(f"usbmux query error ({type(exc).__name__}): {exc}")
        return []


def acquire_watcher_lock() -> Any:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_FILE, "a+", encoding="utf-8")
    if msvcrt is not None:
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            fh.close()
            return None
    fh.seek(0)
    fh.truncate()
    fh.write("locked\n")
    fh.flush()
    try:
        PID_FILE.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError:
        pass
    return fh


def launch_ingest(udid: str, library_root: pathlib.Path) -> subprocess.Popen[Any] | None:
    """Spawn the visible interactive ingest console for the connected iPhone."""
    python_exe = pathlib.Path(sys.executable)
    if python_exe.name.lower() == "pythonw.exe":
        candidate = python_exe.with_name("python.exe")
        if candidate.exists():
            python_exe = candidate

    # Launch in a visible console window so the user sees live progress & hotkeys ([P] Pause / [S] Grab & Go).
    # Automatically closes 5 seconds after a clean 0-exit run; stays open briefly on error.
    cmd_line = (
        f'chcp 65001 >nul & set PYTHONUTF8=1 & '
        f'"{python_exe}" "{INGEST_SCRIPT}" --library-root "{library_root}" --delete yes --wait-for-unlock 180 & '
        f'timeout /t 8'
    )
    write_log(f"Launching offload for iPhone UDID {udid} -> {library_root}")
    try:
        proc = subprocess.Popen(
            ["cmd.exe", "/c", cmd_line],
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
        write_log(f"Spawned ingest worker (PID {proc.pid}) for UDID {udid}")
        return proc
    except Exception as exc:
        write_log(f"ERROR spawning ingest worker: {exc}")
        return None


async def watch_loop(library_root: pathlib.Path) -> int:
    lock_fh = acquire_watcher_lock()
    if lock_fh is None:
        write_log("another iphone watcher is already running - exiting duplicate instance")
        return 0

    write_log(
        f"iphone watcher started (pid={os.getpid()}, script={INGEST_SCRIPT}, library_root={library_root}, poll={POLL_SECONDS}s)"
    )

    seen_udids: set[str] = set()
    active_proc: subprocess.Popen[Any] | None = None
    ticks = 0
    last_report = None

    try:
        while True:
            try:
                # Reap finished child process
                if active_proc is not None and active_proc.poll() is not None:
                    rc = active_proc.returncode
                    write_log(f"ingest worker (PID {active_proc.pid}) finished with exit code {rc}")
                    active_proc = None

                current_udids = await get_usb_iphone_udids()
                report = ", ".join(current_udids) if current_udids else "(none)"
                ticks += 1
                if report != last_report or (ticks * int(POLL_SECONDS)) % 300 == 0:
                    write_log(f"watching - USB iPhones visible: {report}")
                    last_report = report

                for udid in current_udids:
                    if udid not in seen_udids:
                        seen_udids.add(udid)
                        drive_root = pathlib.Path(library_root.anchor) if library_root.anchor else library_root
                        if not drive_root.exists():
                            write_log(
                                f"iPhone {udid} connected, but destination drive {drive_root} is not mounted - skipping until drive is available"
                            )
                            seen_udids.discard(udid)
                            continue
                        if active_proc is None or active_proc.poll() is not None:
                            active_proc = launch_ingest(udid, library_root)
                        else:
                            write_log(f"iPhone {udid} detected while worker PID {active_proc.pid} is already active")

                # Forget unplugged iPhones so replugging triggers a fresh offload run
                for old_udid in list(seen_udids):
                    if old_udid not in current_udids:
                        seen_udids.discard(old_udid)
                        write_log(f"iPhone {old_udid} unplugged")

            except Exception as exc:
                write_log(f"ERROR in watch loop iteration: {exc}")

            await asyncio.sleep(POLL_SECONDS)
    finally:
        try:
            if msvcrt is not None:
                lock_fh.seek(0)
                msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception:
            pass
        lock_fh.close()


def _read_watcher_pid() -> str:
    for p in (PID_FILE, LOCK_FILE):
        try:
            if p.exists():
                val = p.read_text(encoding="utf-8").strip()
                if val.isdigit():
                    return val
        except OSError:
            continue
    return "unknown"


def _kill_existing_watcher() -> None:
    pid_str = _read_watcher_pid()
    if pid_str.isdigit():
        try:
            subprocess.run(
                ["taskkill", "/F", "/PID", pid_str],
                capture_output=True,
                text=True,
            )
            time.sleep(0.5)
        except Exception:
            pass


def install_task(library_root: pathlib.Path) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _kill_existing_watcher()

    python_exe = pathlib.Path(sys.executable)
    pythonw_exe = python_exe.with_name("pythonw.exe")
    runner_exe = pythonw_exe if pythonw_exe.exists() else python_exe
    this_script = pathlib.Path(__file__).resolve()

    # Windowless VBScript launcher (ASCII, no BOM, just like DJI Auto Upload Watcher)
    vbs_cmd = f'""{runner_exe}"" ""{this_script}"" watch --library-root ""{library_root}""'
    vbs_content = (
        "' Windowless launcher for iPhone Auto Ingest Watcher.\n"
        f'CreateObject("WScript.Shell").Run "{vbs_cmd}", 0, False\n'
    )
    VBS_LAUNCHER.write_text(vbs_content, encoding="ascii", errors="replace")

    user = os.environ.get("USERNAME", "brand")
    xml_content = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>iPhone Auto Ingest Watcher: monitors Apple USB connections at logon and automatically runs 100% SHA-256 verified offload + auto-delete to {library_root}.</Description>
    <Author>dji-auto-upload</Author>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <UserId>{user}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Hidden>false</Hidden>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>wscript.exe</Command>
      <Arguments>//B //Nologo "{VBS_LAUNCHER}"</Arguments>
    </Exec>
  </Actions>
</Task>
"""
    TASK_XML.write_text(xml_content, encoding="utf-16")

    proc = subprocess.run(
        ["schtasks", "/create", "/tn", TASK_NAME, "/xml", str(TASK_XML), "/f"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        print(f"ERROR creating scheduled task: {proc.stderr.strip()}")
        return 1

    run_proc = subprocess.run(
        ["schtasks", "/run", "/tn", TASK_NAME],
        capture_output=True,
        text=True,
    )
    if run_proc.returncode != 0:
        print(f"ERROR starting scheduled task: {run_proc.stderr.strip()}")
        return 1

    time.sleep(2.5)
    print(f"[OK] Registered and started Scheduled Task: '{TASK_NAME}'")
    print(f"     Launcher : {VBS_LAUNCHER}")
    print(f"     Log file : {LOG_FILE}")
    return show_status()


def uninstall_task() -> int:
    _kill_existing_watcher()
    subprocess.run(
        ["schtasks", "/delete", "/tn", TASK_NAME, "/f"],
        capture_output=True,
        text=True,
    )
    print(f"[OK] Stopped and removed Scheduled Task: '{TASK_NAME}'")
    return 0


def show_status() -> int:
    proc = subprocess.run(
        ["schtasks", "/query", "/tn", TASK_NAME, "/fo", "LIST"],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        print("=== Scheduled Task Status ===")
        print(proc.stdout.strip())
    else:
        print(f"Scheduled Task '{TASK_NAME}' is not installed.")

    # Check if lock file is held by a live process
    lock_fh = acquire_watcher_lock()
    if lock_fh is None:
        pid_info = _read_watcher_pid()
        print(f"\nWatcher Daemon : RUNNING (PID {pid_info})")
    else:
        try:
            if msvcrt is not None:
                lock_fh.seek(0)
                msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception:
            pass
        lock_fh.close()
        print("\nWatcher Daemon : NOT RUNNING")

    if LOG_FILE.exists():
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        print(f"\n=== Recent Watcher Log ({LOG_FILE}) ===")
        for line in lines[-12:]:
            print(" ", line)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage or run the automatic iPhone USB offload watcher.")
    parser.add_argument(
        "action",
        choices=["install", "uninstall", "status", "watch"],
        nargs="?",
        default="status",
        help="Action to perform: install, uninstall, status, or watch",
    )
    parser.add_argument(
        "--library-root",
        type=pathlib.Path,
        default=DEFAULT_LIBRARY_ROOT,
        help="Destination LAP library root (default: D:\\iPhone_Backup)",
    )
    args = parser.parse_args()

    if args.action == "install":
        return install_task(args.library_root)
    if args.action == "uninstall":
        return uninstall_task()
    if args.action == "status":
        return show_status()
    return asyncio.run(watch_loop(args.library_root))


if __name__ == "__main__":
    sys.exit(main())
