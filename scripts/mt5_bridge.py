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

def start():
    wine=shutil.which(WINE)
    if not wine: raise SystemExit("Wine executable not found: "+WINE)
    terminal=locate_terminal()
    if not SERVER_EXE.is_file(): raise SystemExit("mt5server.exe missing. Run: python scripts/mt5_bridge.py install")
    env=wine_environment()
    STATE_DIR.mkdir(parents=True,exist_ok=True)
    if not process_running(terminal.name):
        terminal_proc=subprocess.Popen([wine,str(terminal)],cwd=str(terminal.parent),env=env,
                         stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        TERMINAL_PID_FILE.write_text(str(terminal_proc.pid),encoding="ascii")
    if port_open():
        print("MT5 bridge already listening on 127.0.0.1:"+str(PORT)); return
    STATE_DIR.mkdir(parents=True,exist_ok=True)
    with LOG_FILE.open("ab") as log:
        proc=subprocess.Popen([wine,str(SERVER_EXE),"--port",str(PORT)],cwd=str(SERVER_EXE.parent),
            env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True,close_fds=True)
    PID_FILE.write_text(str(proc.pid),encoding="ascii")
    deadline=time.monotonic()+35
    while time.monotonic()<deadline:
        if port_open(): print("MT5 bridge ready at 127.0.0.1:"+str(PORT)); print("Log:",LOG_FILE); return
        if proc.poll() is not None: break
        time.sleep(0.5)
    raise SystemExit("MT5 bridge did not start. Inspect "+str(LOG_FILE))

def status():
    terminal=process_running("terminal64.exe") or process_running("terminal.exe")
    server=process_running("mt5server.exe"); listening=port_open()
    print("WINEPREFIX:",PREFIX)
    print("MT5 terminal:", "running" if terminal else "not detected")
    print("MT5 bridge:", "running" if server else "not detected")
    print(f"Bridge TCP 127.0.0.1:{PORT}:", "open" if listening else "closed")
    print("Bridge log:",LOG_FILE)
    return 0 if listening else 1

def _stop_process_group(pid_file: Path, label: str) -> None:
    if not pid_file.is_file():
        print(f"No manager-owned {label} PID file; leaving externally started process untouched.")
        return
    try:
        pid=int(pid_file.read_text(encoding="ascii").strip())
        os.killpg(pid,signal.SIGTERM)
        deadline=time.monotonic()+8
        while time.monotonic()<deadline:
            try: os.kill(pid,0)
            except ProcessLookupError: break
            time.sleep(0.2)
        else:
            try: os.killpg(pid,signal.SIGKILL)
            except ProcessLookupError: pass
        print(f"Stopped manager-owned {label} process group",pid)
    except ProcessLookupError:
        print(f"{label} process already stopped.")
    finally:
        pid_file.unlink(missing_ok=True)

def stop():
    # Stop the bridge first so no client can submit new requests, then the
    # terminal that this manager itself launched. Externally launched MT5
    # instances are deliberately not killed.
    _stop_process_group(PID_FILE,"MT5 bridge")
    _stop_process_group(TERMINAL_PID_FILE,"MT5 terminal")

def main():
    parser=argparse.ArgumentParser(description="BULLIONYX MT5 Wine bridge manager")
    sub=parser.add_subparsers(dest="command",required=True)
    p=sub.add_parser("install"); p.add_argument("--force",action="store_true")
    sub.add_parser("start"); sub.add_parser("status"); sub.add_parser("stop")
    args=parser.parse_args()
    if args.command=="install": install(args.force); return 0
    if args.command=="start": start(); return 0
    if args.command=="status": return status()
    if args.command=="stop": stop(); return 0
    return 2
if __name__=="__main__": raise SystemExit(main())
