from __future__ import annotations

import os
import plistlib
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from .config import ScheduleConfig, resolve_memory_home

SCAN_LABEL = "local.trimemory.scan"
CONSOLIDATE_LABEL = "local.trimemory.consolidate"


def _agent_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def _load_plist(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        with path.open("rb") as handle:
            data = plistlib.load(handle)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _plist_matches_home(data: dict[str, Any] | None, target_home: Path) -> bool:
    if not data:
        return False
    args = data.get("ProgramArguments")
    if not isinstance(args, list):
        return False
    for idx, item in enumerate(args):
        if item == "--home" and idx + 1 < len(args) and isinstance(args[idx + 1], str):
            try:
                return Path(args[idx + 1]).expanduser().resolve() == target_home
            except OSError:
                return False
    return False


def _atomic_write_plist(path: Path, data: dict[str, Any]) -> None:
    contents = plistlib.dumps(data)
    fd, temporary = tempfile.mkstemp(prefix=".trimemory-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, str(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _is_job_loaded(label: str) -> bool:
    uid = os.getuid()
    try:
        res = subprocess.run(
            ["launchctl", "print", f"gui/{uid}/{label}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _reload_job(label: str, plist_path: Path) -> tuple[bool, str]:
    uid = os.getuid()
    domain = f"gui/{uid}"
    try:
        if _is_job_loaded(label):
            subprocess.run(
                ["launchctl", "bootout", domain, str(plist_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            for _ in range(10):
                if not _is_job_loaded(label):
                    break
                time.sleep(0.1)
        last_err = ""
        for attempt in range(3):
            boot = subprocess.run(
                ["launchctl", "bootstrap", domain, str(plist_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if boot.returncode == 0:
                return True, ""
            last_err = (boot.stderr or boot.stdout or f"exit {boot.returncode}").strip()
            if attempt < 2:
                time.sleep(0.2)
        return False, last_err
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def inspect_launchd_schedule(memory_home: str | Path | None = None) -> dict[str, Any]:
    home = resolve_memory_home(memory_home)
    adir = _agent_dir()
    scan_path = adir / f"{SCAN_LABEL}.plist"
    cons_path = adir / f"{CONSOLIDATE_LABEL}.plist"
    scan_data = _load_plist(scan_path)
    cons_data = _load_plist(cons_path)

    scan_owned = _plist_matches_home(scan_data, home)
    cons_owned = _plist_matches_home(cons_data, home)
    managed = scan_owned and cons_owned

    cal = (cons_data or {}).get("StartCalendarInterval") if cons_owned else None
    plist_hour = cal.get("Hour") if isinstance(cal, dict) else None
    plist_min = cal.get("Minute") if isinstance(cal, dict) else None
    plist_interval = (scan_data or {}).get("StartInterval") if scan_owned else None

    return {
        "managed": managed,
        "scan_plist_exists": scan_owned,
        "consolidate_plist_exists": cons_owned,
        "scan_loaded": _is_job_loaded(SCAN_LABEL) if scan_owned else False,
        "consolidate_loaded": _is_job_loaded(CONSOLIDATE_LABEL) if cons_owned else False,
        "scan_interval_sec": int(plist_interval) if isinstance(plist_interval, int) else None,
        "consolidate_hour": int(plist_hour) if isinstance(plist_hour, int) else None,
        "consolidate_minute": int(plist_min) if isinstance(plist_min, int) else None,
    }


def apply_launchd_schedule(memory_home: str | Path | None, schedule: ScheduleConfig) -> dict[str, Any]:
    home = resolve_memory_home(memory_home)
    adir = _agent_dir()
    scan_path = adir / f"{SCAN_LABEL}.plist"
    cons_path = adir / f"{CONSOLIDATE_LABEL}.plist"
    scan_data = _load_plist(scan_path)
    cons_data = _load_plist(cons_path)

    scan_owned = _plist_matches_home(scan_data, home)
    cons_owned = _plist_matches_home(cons_data, home)
    reloaded: list[str] = []
    errors: list[str] = []

    if scan_owned and scan_data is not None:
        desired_sec = int(schedule.scan_interval_minutes) * 60
        was_loaded = _is_job_loaded(SCAN_LABEL)
        if scan_data.get("StartInterval") != desired_sec or not was_loaded:
            scan_data["StartInterval"] = desired_sec
            _atomic_write_plist(scan_path, scan_data)
            ok, err = _reload_job(SCAN_LABEL, scan_path)
            if ok:
                reloaded.append(SCAN_LABEL)
            else:
                errors.append(f"{SCAN_LABEL}: {err}")

    if cons_owned and cons_data is not None:
        desired_cal = {"Hour": int(schedule.consolidate_hour), "Minute": int(schedule.consolidate_minute)}
        was_loaded = _is_job_loaded(CONSOLIDATE_LABEL)
        if cons_data.get("StartCalendarInterval") != desired_cal or not was_loaded:
            cons_data["StartCalendarInterval"] = desired_cal
            _atomic_write_plist(cons_path, cons_data)
            ok, err = _reload_job(CONSOLIDATE_LABEL, cons_path)
            if ok:
                reloaded.append(CONSOLIDATE_LABEL)
            else:
                errors.append(f"{CONSOLIDATE_LABEL}: {err}")

    status = inspect_launchd_schedule(home)
    status["reloaded"] = reloaded
    status["errors"] = errors
    return status
