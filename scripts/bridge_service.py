"""Standalone single-instance watchdog for local Feishu bridge with rotating file logs."""
from __future__ import annotations

import msvcrt
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
VENV_PYTHON = BASE_DIR / ".venv" / "Scripts" / "python.exe"
LOCK_FILE = BASE_DIR / "bridge.lock"
LOG_FILE = BASE_DIR / "bridge.log"
MAX_LOG_BYTES = 10 * 1024 * 1024


def _resolve_bridge_script() -> Path:
    for name in ("video2_bridge.py", "feishu_local_bridge.py"):
        cand = BASE_DIR / name
        if cand.is_file():
            return cand
    return BASE_DIR / "feishu_local_bridge.py"


def _append_log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [watchdog] {msg}\n"
    try:
        with LOG_FILE.open("a", encoding="utf-8", errors="replace") as f:
            f.write(line)
    except Exception:
        pass


def _rotate_log_if_needed() -> None:
    try:
        if LOG_FILE.is_file() and LOG_FILE.stat().st_size > MAX_LOG_BYTES:
            old_log = BASE_DIR / "bridge.log.1"
            if old_log.exists():
                old_log.unlink()
            LOG_FILE.replace(old_log)
    except Exception:
        pass


def main() -> int:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    lock_fh = LOCK_FILE.open("a+", encoding="utf-8")
    try:
        lock_fh.seek(0)
        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return 0

    lock_fh.seek(0)
    lock_fh.truncate()
    lock_fh.write(f"pid={os.getpid()}\n")
    lock_fh.flush()

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    _append_log(f"Started independent bridge watchdog (pid={os.getpid()})")

    try:
        while True:
            _rotate_log_if_needed()
            py_exe = str(VENV_PYTHON if VENV_PYTHON.is_file() else Path(sys.executable))
            bridge_script = _resolve_bridge_script()
            with LOG_FILE.open("a", encoding="utf-8", errors="replace") as log_f:
                proc = subprocess.Popen(
                    [py_exe, "-u", str(bridge_script)],
                    cwd=str(BASE_DIR),
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    creationflags=creation_flags,
                )
                _append_log(f"Spawned {bridge_script.name} (pid={proc.pid})")
                rc = proc.wait()
            _append_log(f"{bridge_script.name} exited with code {rc}; restarting in 5s...")
            time.sleep(5)
    finally:
        try:
            lock_fh.seek(0)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
            lock_fh.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
