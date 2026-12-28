"""Local foreground-supervisor control routes for the BULLIONYX dashboard."""
from __future__ import annotations

import os
import signal
import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/v1", tags=["platform-supervisor"])
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def supervisor_pid_file() -> Path:
    configured = os.getenv("BULLIONYX_SUPERVISOR_PID_FILE", "").strip()
    return Path(configured).expanduser() if configured else PROJECT_ROOT / "data" / "runtime" / "pids" / "supervisor.pid"


def managed_supervisor_pid() -> int | None:
    path = supervisor_pid_file()
    try:
        pid = int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    if pid <= 1 or pid == os.getpid():
        return None
    try:
        os.kill(pid, 0)
        process_cwd = Path(os.readlink(f"/proc/{pid}/cwd")).resolve()
        command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(bytes([0]), b" ").decode(errors="replace")
    except (OSError, ProcessLookupError):
        return None
    if process_cwd != PROJECT_ROOT or "launch.sh" not in command:
        return None
    return pid


def schedule_supervisor_shutdown(pid: int) -> None:
    """Stop the supervisor and its active foreground child after the HTTP response."""
    def stop() -> None:
        try:
            supervisor_group = os.getpgid(pid)
            children_path = Path(f"/proc/{pid}/task/{pid}/children")
            children = children_path.read_text(encoding="ascii").split()
            # Startup helpers (for example the MT5 login probe) share the
            # supervisor's foreground process group. Signal only those
            # children; detached service and Wine process groups are stopped
            # by launch.sh's orderly cleanup path.
            for child_text in children:
                try:
                    child = int(child_text)
                    if os.getpgid(child) != supervisor_group:
                        continue
                    child_command = (
                        Path(f"/proc/{child}/cmdline")
                        .read_bytes()
                        .replace(bytes([0]), b" ")
                        .decode(errors="replace")
                    )
                    # Let the MT5 manager finish writing its ownership PID
                    # files before the shell trap calls manager stop().
                    if "mt5_bridge.py" in child_command:
                        continue
                    os.kill(child, signal.SIGTERM)
                except (OSError, ProcessLookupError, ValueError):
                    continue
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    timer = threading.Timer(0.6, stop)
    timer.daemon = True
    timer.start()


@router.post("/engine/terminate", status_code=202)
async def terminate_engine():
    """Terminate the complete platform owned by the foreground launch.sh process."""
    pid = managed_supervisor_pid()
    if pid is None:
        raise HTTPException(
            status_code=409,
            detail="The foreground BULLIONYX supervisor is not running or is not owned by this project. Start the platform with ./launch.sh first.",
        )
    schedule_supervisor_shutdown(pid)
    return {
        "status": "terminating",
        "supervisor_pid": pid,
        "scope": ["autonomous_runner", "dashboard", "rag_api", "mcp", "mt5_bridge", "manager_owned_mt5_terminal"],
        "open_positions": "left at the broker with existing SL/TP; no forced close orders are sent",
    }
