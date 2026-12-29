from __future__ import annotations

import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts" / "keep_awake.sh"
LAUNCHER = ROOT / "launch.sh"


def test_keep_awake_helper_requests_blocking_sleep_idle_and_lid_inhibitors(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture = tmp_path / "inhibitor-args.txt"
    fake_inhibitor = bin_dir / "systemd-inhibit"
    fake_inhibitor.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$@\" > \"$CAPTURE_FILE\"\n",
        encoding="utf-8",
    )
    fake_inhibitor.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}/usr/bin:/bin"
    env["CAPTURE_FILE"] = str(capture)

    completed = subprocess.run(
        ["/bin/bash", str(HELPER), "/bin/bash", "-c", "exit 0"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    args = capture.read_text(encoding="utf-8").splitlines()
    assert args[:4] == [
        "--what=sleep:idle:handle-lid-switch:handle-suspend-key:handle-hibernate-key",
        "--mode=block",
        "--who=BULLIONYX",
        "--why=BULLIONYX is supervising MT5 and the XAUUSD trading platform",
    ]
    assert args[4:] == ["--", "/bin/bash", "-c", "exit 0"]


def test_keep_awake_helper_fails_closed_when_systemd_inhibit_is_missing(tmp_path):
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    env = os.environ.copy()
    env["PATH"] = str(empty_path)

    completed = subprocess.run(
        ["/bin/bash", str(HELPER), "/bin/true"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 127
    assert "systemd-inhibit is unavailable" in completed.stderr


def test_launcher_wraps_only_normal_start_with_keep_awake_helper():
    source = LAUNCHER.read_text(encoding="utf-8")

    assert 'LAUNCH_ORIGINAL_ARGS=("$@")' in source
    assert 'if [[ "$ACTION" == "start"' in source
    assert 'KEEP_AWAKE="${KEEP_AWAKE:-true}"' in source
    assert 'exec bash "$KEEP_AWAKE_HELPER" "$ROOT/launch.sh" "${LAUNCH_ORIGINAL_ARGS[@]}"' in source
    assert 'BULLIONYX_SLEEP_INHIBIT_ACTIVE' in source
