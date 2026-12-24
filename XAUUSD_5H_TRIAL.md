# Archived: Five-hour XAUUSD validation trial

This document described the temporary five-hour validation harness. It is no longer the operating procedure for BULLIONYX.

The current system is a persistent, dashboard-managed autonomous XAUUSD engine. The `launch.sh` command starts platform services only; it does not start a timed trader process. Start and stop autonomous trading explicitly from the dashboard.

Use the current operating guide:

- [AUTONOMOUS_TRADING.md](AUTONOMOUS_TRADING.md)

The historical `scripts/run_xauusd_5h_demo.py` file is retained as a legacy validation utility. It is not started by `launch.sh` and is not the production dashboard runner.
