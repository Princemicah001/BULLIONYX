#!/usr/bin/env python3
"""Manage the local MetaTrader 5 Wine bridge used by BULLIONYX."""
from __future__ import annotations
import argparse, os, shutil, signal, socket, subprocess, sys, time, urllib.request
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
PREFIX=Path(os.environ.get("WINEPREFIX",str(Path.home()/".mt5"))).expanduser()
PORT=int(os.environ.get("MT5_LINUX_PORT","18812"))
WINE=os.environ.get("WINE_BIN","wine")
SERVER_URL="https://github.com/lucas-campagna/mt5linux/releases/download/server-1.0.0/mt5server.exe"
SERVER_EXE=Path(os.environ.get("MT5_SERVER_EXE",str(PREFIX/"drive_c"/"mt5server.exe"))).expanduser()
STATE_DIR=Path(os.environ.get("XDG_STATE_HOME",str(Path.home()/".local"/"state")))/"bullionyx"
PID_FILE=STATE_DIR/"mt5server.pid"
TERMINAL_PID_FILE=STATE_DIR/"mt5terminal.pid"
LOG_FILE=STATE_DIR/"mt5server.log"
TERMINAL_LOG_FILE=Path(os.environ.get("MT5_TERMINAL_LOG",str(STATE_DIR/"mt5terminal.log"))).expanduser()

def wine_environment():
    env=os.environ.copy(); env["WINEPREFIX"]=str(PREFIX); return env

def locate_terminal():
    explicit=os.environ.get("MT5_TERMINAL_EXE")
    candidates=[Path(explicit).expanduser()] if explicit else []
    drive=PREFIX/"drive_c"
    candidates.extend([drive/"Program Files"/"MetaTrader 5"/"terminal64.exe",
                       drive/"Program Files (x86)"/"MetaTrader 5"/"terminal.exe"])
    for path in candidates:
        if path.is_file(): return path
    raise SystemExit("MetaTrader 5 terminal not found. Set MT5_TERMINAL_EXE or check WINEPREFIX="+str(PREFIX))

def port_open():
    try:
        with socket.create_connection(("127.0.0.1",PORT),timeout=0.7): return True
    except OSError: return False

def process_running(fragment):
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try: raw=cmdline.read_bytes().replace(b"\0",b" ").decode(errors="ignore")
        except OSError: continue
        if int(cmdline.parent.name)==os.getpid(): continue
        if fragment.lower() in raw.lower(): return True
    return False

def install(force=False):
    if not shutil.which(WINE): raise SystemExit("Wine executable not found: "+WINE)
    venv=ROOT/".venv"/"bin"/"python"
    python=str(venv if venv.is_file() else Path(sys.executable))
    subprocess.run([python,"-m","pip","install","-r",str(ROOT/"requirements-mt5-linux.txt")],check=True)
    SERVER_EXE.parent.mkdir(parents=True,exist_ok=True)
    if SERVER_EXE.exists() and not force:
        if SERVER_EXE.read_bytes()[:2]==b"MZ" and SERVER_EXE.stat().st_size>1_000_000:
            print("MT5 bridge server already installed:",SERVER_EXE); return
    temporary=SERVER_EXE.with_suffix(".exe.download")
    request=urllib.request.Request(SERVER_URL,headers={"User-Agent":"BULLIONYX-MT5-setup/1.0"})
    try:
        with urllib.request.urlopen(request,timeout=90) as response, temporary.open("wb") as output:
            shutil.copyfileobj(response,output)
        with temporary.open("rb") as downloaded:
            signature=downloaded.read(2)
        if temporary.stat().st_size<1_000_000 or signature!=b"MZ":
            raise RuntimeError(
                "The upstream download did not produce a valid Windows PE executable. "
                "Expected mt5server.exe from the pinned server-1.0.0 release."
            )
        temporary.replace(SERVER_EXE)
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        raise SystemExit(
            "Could not download the MT5 bridge server. Check internet/DNS access and retry. "
            f"Source: {SERVER_URL}. Cause: {exc}"
        ) from exc
    print("Installed MT5 bridge server:",SERVER_EXE)

def _install_conversion_helper(connection, helper_code, obtain):
    """Install mt5linux's result converter in the server's persistent globals.

    The upstream server's exposed_execute() calls exec(code) in a temporary
    method-local namespace. A plain function definition therefore disappears
    before the next exposed_eval() request. Executing the helper explicitly
    against globals() makes it available to subsequent requests and to every
    RPyC session handled by this server process.
    """
    bootstrap = f"exec({helper_code!r}, globals(), globals())"
    connection.execute(bootstrap)
    # Evaluate the probe expression remotely. Passing a client-side dict as
    # an argument would make RPyC expose it as a BaseNetref proxy; the converter
    # recursively reconstructs tuples/lists and would then try to instantiate
    # that proxy type (which requires RPyC's internal id_pack). A server-side
    # literal exercises the conversion helper using native remote objects.
    probe = {"__bullionyx_probe__": [1, 2, {"ok": True}]}
    probe_expression = "_mt5linux_to_plain({'__bullionyx_probe__': [1, 2, {'ok': True}]})"
    converted = obtain(connection.eval(probe_expression))
    if converted != probe:
        raise RuntimeError("The MT5 RPyC conversion-helper round-trip returned unexpected data.")


def _verify_rpyc_server():
    """Verify the RPyC protocol and repair mt5linux's helper namespace before clients connect."""
    try:
        import rpyc
        from mt5linux._container_manager import HELPER_CODE
    except Exception as exc:
        raise RuntimeError(
            "Cannot verify the MT5 RPyC bridge because rpyc/mt5linux is unavailable "
            f"({type(exc).__name__}: {exc}). Install requirements-mt5-linux.txt."
        ) from exc

    connection = rpyc.classic.connect("127.0.0.1", PORT)
    try:
        connection._config["sync_request_timeout"] = 10
        _install_conversion_helper(connection, HELPER_CODE, rpyc.classic.obtain)
    finally:
        connection.close()


def start():
    wine=shutil.which(WINE)
    if not wine: raise SystemExit("Wine executable not found: "+WINE)
    terminal=locate_terminal()
    if not SERVER_EXE.is_file(): raise SystemExit("mt5server.exe missing. Run: python scripts/mt5_bridge.py install")
    env=wine_environment()
    STATE_DIR.mkdir(parents=True,exist_ok=True)
    if not process_running(terminal.name):
        TERMINAL_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with TERMINAL_LOG_FILE.open("ab") as terminal_log:
            terminal_proc=subprocess.Popen(
                [wine,str(terminal)],
                cwd=str(terminal.parent),
                env=env,
                stdout=terminal_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        TERMINAL_PID_FILE.write_text(str(terminal_proc.pid),encoding="ascii")
        print(f"MT5 terminal process started (PID {terminal_proc.pid}); diagnostics: {TERMINAL_LOG_FILE}", flush=True)
    else:
        print("MT5 terminal process already exists; preserving its existing ownership.", flush=True)
    if port_open():
        try:
            _verify_rpyc_server()
        except Exception as exc:
            raise SystemExit(
                "MT5 bridge TCP port is open, but its RPyC/mt5linux compatibility "
                f"check failed: {type(exc).__name__}: {exc}"
            ) from exc
        print("MT5 bridge already listening; RPyC protocol and conversion helper verified at 127.0.0.1:"+str(PORT))
        return
    STATE_DIR.mkdir(parents=True,exist_ok=True)
    with LOG_FILE.open("ab") as log:
        # The upstream RPyC server defaults to 0.0.0.0 and has no authentication.
        # Keep this trading bridge reachable only from the local host.
        proc=subprocess.Popen(
            [wine,str(SERVER_EXE),"--host","127.0.0.1","--port",str(PORT)],
            cwd=str(SERVER_EXE.parent),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    PID_FILE.write_text(str(proc.pid),encoding="ascii")
    deadline=time.monotonic()+35
    while time.monotonic()<deadline:
        if port_open():
            try:
                _verify_rpyc_server()
            except Exception as exc:
                raise SystemExit(
                    "MT5 bridge opened its TCP port but failed the RPyC/mt5linux "
                    f"compatibility check: {type(exc).__name__}: {exc}. "
                    "Inspect "+str(LOG_FILE)
                ) from exc
            print("MT5 bridge ready: loopback RPyC and mt5linux conversion helper verified at 127.0.0.1:"+str(PORT))
            print("Log:",LOG_FILE)
            return
        if proc.poll() is not None: break
        time.sleep(0.5)
    raise SystemExit("MT5 bridge did not start. Inspect "+str(LOG_FILE))

def restart_managed_stack():
    """Restart only terminal/bridge processes owned by this manager."""
    terminal_owned = False
    bridge_owned = False
    try:
        if TERMINAL_PID_FILE.is_file():
            terminal_owned = _managed_process_group_matches(
                int(TERMINAL_PID_FILE.read_text(encoding="ascii").strip()),
                ("terminal64.exe", "terminal.exe"),
            )
    except (OSError, ValueError):
        terminal_owned = False
    try:
        if PID_FILE.is_file():
            bridge_owned = _managed_process_group_matches(
                int(PID_FILE.read_text(encoding="ascii").strip()),
                "mt5server.exe",
            )
    except (OSError, ValueError):
        bridge_owned = False
    if not terminal_owned and not bridge_owned:
        raise SystemExit(
            "No manager-owned MT5 terminal or RPyC process was found; "
            "refusing to restart externally managed MT5 processes."
        )
    # Stop only the manager-owned process groups. Do not call wineserver -k:
    # that prefix-wide action could affect unrelated Wine applications.
    if bridge_owned:
        _stop_process_group(PID_FILE,"MT5 bridge","mt5server.exe")
    if terminal_owned:
        _stop_process_group(
            TERMINAL_PID_FILE,"MT5 terminal",("terminal64.exe", "terminal.exe")
        )
    start()

def restart_server():
    """Restart only the manager-owned RPyC bridge, preserving the MT5 terminal."""
    stopped = _stop_process_group(PID_FILE,"MT5 bridge","mt5server.exe")
    if not stopped and port_open():
        raise SystemExit(
            "The RPyC port is open but this manager does not own its server process; "
            "refusing to terminate an externally managed MT5 bridge."
        )
    start()

def status():
    terminal=process_running("terminal64.exe") or process_running("terminal.exe")
    server=process_running("mt5server.exe"); listening=port_open()
    terminal_owned = False
    bridge_owned = False
    if TERMINAL_PID_FILE.is_file():
        try:
            terminal_pid = int(TERMINAL_PID_FILE.read_text().strip())
            terminal_owned = _managed_process_group_matches(terminal_pid, ("terminal64.exe", "terminal.exe"))
        except (OSError, ValueError):
            pass
    if PID_FILE.is_file():
        try:
            bridge_owned = _managed_process_group_matches(int(PID_FILE.read_text().strip()), "mt5server.exe")
        except (OSError, ValueError):
            pass
    print("WINEPREFIX:",PREFIX)
    print("MT5 terminal:", "running" if terminal else "not detected")
    print("MT5 bridge:", "running" if server else "not detected")
    print(f"Bridge TCP 127.0.0.1:{PORT}:", "open" if listening else "closed")
    print("Manager-owned processes:", int(terminal_owned) + int(bridge_owned))
    print("Bridge log:",LOG_FILE)
    print("Terminal log:",TERMINAL_LOG_FILE)
    return 0 if listening else 1

def _managed_process_group_matches(pgid: int, expected_fragment: str | tuple[str, ...]) -> bool:
    """Verify a recorded session's process group still contains its MT5 executable.

    Wine may exit its original wrapper PID after spawning the terminal while
    the terminal remains in the same process group. Checking only /proc/<pgid>
    would incorrectly call that live, manager-owned terminal stale. We scan
    group members and require an expected executable match before signalling.
    """
    fragments = (expected_fragment,) if isinstance(expected_fragment, str) else expected_fragment
    fragments = tuple(fragment.lower() for fragment in fragments)
    if not fragments or pgid <= 1:
        return False
    for cmdline_path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            process_pid = int(cmdline_path.parent.name)
            if process_pid == os.getpid() or os.getpgid(process_pid) != pgid:
                continue
            command = cmdline_path.read_bytes().replace(bytes([0]), b" ").decode(errors="ignore").lower()
            if any(fragment in command for fragment in fragments):
                return True
        except (OSError, ProcessLookupError, ValueError):
            continue
    return False


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _stop_process_group(pid_file: Path, label: str, expected_fragment: str | tuple[str, ...]) -> bool:
    if not pid_file.is_file():
        print(f"No manager-owned {label} PID file; leaving externally started process untouched.", flush=True)
        return False
    try:
        pid=int(pid_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        pid_file.unlink(missing_ok=True)
        print(f"Removed invalid {label} PID file.", flush=True)
        return False
    try:
        if not _managed_process_group_matches(pid, expected_fragment):
            print(
                f"{label} process group {pid} no longer contains the managed executable; "
                "leaving it untouched.",
                flush=True,
            )
            return False
        os.killpg(pid,signal.SIGTERM)
        deadline=time.monotonic()+10
        while time.monotonic()<deadline and _process_group_exists(pid):
            time.sleep(0.2)
        if _process_group_exists(pid):
            print(f"{label} process group did not exit after SIGTERM; sending SIGKILL.", flush=True)
            try:
                os.killpg(pid,signal.SIGKILL)
            except ProcessLookupError:
                pass
            deadline=time.monotonic()+3
            while time.monotonic()<deadline and _process_group_exists(pid):
                time.sleep(0.1)
        print(f"Stopped manager-owned {label} process group {pid}.", flush=True)
        return True
    except ProcessLookupError:
        print(f"{label} process already stopped.", flush=True)
        return False
    finally:
        pid_file.unlink(missing_ok=True)


def stop():
    # Stop the bridge first so no client can submit new requests, then the
    # terminal started by this manager. Leave externally launched MT5 alone.
    _stop_process_group(PID_FILE,"MT5 bridge","mt5server.exe")
    terminal_stopped = _stop_process_group(TERMINAL_PID_FILE,"MT5 terminal",("terminal64.exe", "terminal.exe"))
    # Close the Wine server only when this manager actually owned the terminal.
    # This keeps a separately managed Wine prefix out of the shutdown path.
    wineserver = shutil.which("wineserver")
    if terminal_stopped and wineserver:
        try:
            result = subprocess.run(
                [wineserver, "-k"],
                env=wine_environment(),
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if result.returncode == 0:
                print(f"Stopped Wine server for manager-owned prefix {PREFIX}.", flush=True)
            elif result.stderr.strip():
                print("Wine server cleanup:", result.stderr.strip(), flush=True)
        except Exception as exc:
            print(f"Wine server cleanup warning: {type(exc).__name__}: {exc}", flush=True)

def main():
    parser=argparse.ArgumentParser(description="BULLIONYX MT5 Wine bridge manager")
    sub=parser.add_subparsers(dest="command",required=True)
    p=sub.add_parser("install"); p.add_argument("--force",action="store_true")
    sub.add_parser("start"); sub.add_parser("status"); sub.add_parser("stop")
    sub.add_parser("restart-server", help="restart only the manager-owned RPyC service; keep MT5 terminal open")
    sub.add_parser("restart-managed", help="restart the terminal and RPyC service only when owned by this manager")
    args=parser.parse_args()
    if args.command=="install": install(args.force); return 0
    if args.command=="start": start(); return 0
    if args.command=="status": return status()
    if args.command=="stop": stop(); return 0
    if args.command=="restart-server": restart_server(); return 0
    if args.command=="restart-managed": restart_managed_stack(); return 0
    return 2
if __name__=="__main__": raise SystemExit(main())
